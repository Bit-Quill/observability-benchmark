# SPDX-License-Identifier: Apache-2.0
"""G-03, the row check after a load: every system holds exactly the rows of the dataset, without a row id.

The tables and indices have no row id column (the target schemas are used as published), so a load is checked by
what its rows add up to. Per signal, the dataset's Parquet files give the expected values and each loaded system is
read for the same values:

  groups  the row count per (service, day, severity number) of the logs and per (service, day, status code) of the
          spans; a missing, duplicated or misplaced row changes at least one count
  totals  rows; distinct non-empty trace ids; min and max timestamp (to the millisecond: the OS-OPT aggregation of a
          date_nanos field gives milliseconds); and the rows carrying each value the loaders place in a map or an
          attribute of their own, and the rows with a captured HTTP route:
            logs   the access lines: the expected count is the generator's (rows of its `logtype` column `access`),
                   each system counts the bodies that start with `logtype=ws:access` (the generator's logtype,
                   http_status, session id and user id are loaded on no system, D-154, D-160, D-161)
            spans  the captured span attribute http.route (the generator's separate route and session id columns
                   are loaded on no system), and the sum of the durations taken modulo 1000003 per row (a plain sum
                   of tier M durations passes 2^53, where the OS-OPT sum aggregation, a double, loses digits)

The expected values are computed once per dataset on the client that loads it and kept beside the dataset
(rowcheck-v2.json); the distinct trace ids are counted from the first 64 bits of each id, partitioned on disk, so a
tier M dataset needs no more memory than one file. A system passes when every group count and every total equals
the expected value. This replaces the row-id checksums of the manifest (sum of row_id mod p), which need a row id
in every table.
"""
from __future__ import annotations

import json
import re
import os
import time
import tempfile
from collections import Counter

VERSION = 2       # 2: no session id, no logtype/http_status (access lines by body prefix); http_route counts the
                  # captured span attribute http.route, not a column
P = 1000003
LOG_GROUP = ("service", "day", "severity_number")
SPAN_GROUP = ("service", "day", "status_code")
LOG_PLACED = ()
ACCESS_PREFIX = "logtype=ws:access"           # the start of every generated access line (generator/obgen/gen.py)
SPAN_PLACED = ("http_route",)
DAY_NS = 86400 * 10**9
# D-308: the W2 table (one signal `w2`): groups per (container, day, level); totals rows, distinct trace ids, min and
# max timestamp, the rows with an HTTP status of 500 or more, and the sum of `bytes` taken modulo P per row
W2_GROUP = ("container", "day", "level")
W2_TOTALS = ("rows", "trace_ids", "ts_min_ms", "ts_max_ms", "bytes_mod_p", "status_5xx")


# ------------------------------------------------------------------ expected values (Parquet)
def _key(*parts) -> str:
    return "|".join(str(p) for p in parts)


def _day(ns: int) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(ns // DAY_NS * 86400, dt.timezone.utc).strftime("%Y-%m-%d")


def _hex64(arr):
    """uint64 of the first 16 hex digits of each 32-digit trace id (pyarrow string array without nulls)."""
    import numpy as np
    import pyarrow as pa
    a = arr.cast(pa.string()) if arr.type != pa.string() else arr
    offs = np.frombuffer(a.buffers()[1], dtype=np.int32)[a.offset:a.offset + len(a) + 1]
    data = np.frombuffer(a.buffers()[2], dtype=np.uint8)
    lens = np.diff(offs)
    if len(a) and not (lens == 32).all():
        raise ValueError("a trace id is not 32 hex digits")
    idx = offs[:-1, None] + np.arange(16)[None, :]
    ch = data[idx]
    nib = np.where(ch <= 57, ch - 48, (ch | 32) - 87).astype(np.uint64)
    out = np.zeros(len(a), dtype=np.uint64)
    for k in range(16):
        out = (out << np.uint64(4)) | nib[:, k]
    return out


def _distinct(parts_dir: str, n_parts: int) -> int:
    import numpy as np
    total = 0
    for p in range(n_parts):
        f = os.path.join(parts_dir, "p%03d.u64" % p)
        if os.path.exists(f):
            total += int(np.unique(np.fromfile(f, dtype=np.uint64)).size)
    return total


BATCH_ROWS = 1_000_000


def _trace_parts(handles, td, tid, n_parts=256):
    """Append the first 64 bits of each non-empty trace id to its partition file (by the top byte)."""
    import numpy as np
    import pyarrow.compute as pc
    tid = tid.filter(pc.and_kleene(pc.is_valid(tid), pc.not_equal(tid, "")))
    h = _hex64(tid)
    part = (h >> np.uint64(56)).astype(np.int64)
    order = np.argsort(part, kind="stable")
    h, part = h[order], part[order]
    cuts = np.searchsorted(part, np.arange(n_parts + 1))
    for p in range(n_parts):
        a, b = cuts[p], cuts[p + 1]
        if b > a:
            if p not in handles:
                handles[p] = open(os.path.join(td, "p%03d.u64" % p), "ab")
            handles[p].write(h[a:b].tobytes())


def expected_w2(files: list, tmp: str | None = None) -> dict:
    """D-308: the expected groups and totals of the W2 table from its Parquet files (W2_GROUP, W2_TOTALS)."""
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    groups, tot = Counter(), Counter()
    tmin = tmax = None
    with tempfile.TemporaryDirectory(dir=tmp) as td:
        handles = {}
        try:
            for f in files:
                for b in pq.ParquetFile(f).iter_batches(batch_size=BATCH_ROWS, columns=[
                        "timestamp", "trace_id", "container", "level", "http_status", "bytes"]):
                    t = pa.Table.from_batches([b])
                    ts = pc.cast(t["timestamp"], pa.int64()).combine_chunks()
                    tot["rows"] += t.num_rows
                    if t.num_rows:
                        mm = pc.min_max(ts)
                        tmin = mm["min"].as_py() if tmin is None else min(tmin, mm["min"].as_py())
                        tmax = mm["max"].as_py() if tmax is None else max(tmax, mm["max"].as_py())
                    day = pc.cast(pc.divide(ts, pa.scalar(DAY_NS, pa.int64())), pa.int64())
                    g = pa.table({"c": t["container"], "d": day, "l": t["level"]}).group_by(["c", "d", "l"]).aggregate(
                        [("c", "count")])
                    for c, d, lv, n in zip(g["c"].to_pylist(), g["d"].to_pylist(), g["l"].to_pylist(),
                                           g["c_count"].to_pylist()):
                        groups[_key(c, _day(int(d) * DAY_NS), lv)] += int(n)
                    st = t["http_status"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.int64)
                    tot["status_5xx"] += int((st >= 500).sum())
                    by = t["bytes"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.uint64)
                    tot["bytes_mod_p"] += int((by % np.uint64(P)).astype(np.int64).sum())
                    _trace_parts(handles, td, t["trace_id"].combine_chunks())
        finally:
            for fh in handles.values():
                fh.close()
        tot["trace_ids"] = _distinct(td, 256)
    tot.setdefault("status_5xx", 0)
    tot.setdefault("bytes_mod_p", 0)
    out = {"groups": dict(sorted(groups.items())), "totals": dict(tot)}
    out["totals"]["ts_min_ms"] = (tmin // 10**6) if tmin is not None else None
    out["totals"]["ts_max_ms"] = (tmax // 10**6) if tmax is not None else None
    return out


def expected_signal(files: list, signal: str, tmp: str | None = None) -> dict:
    """The expected groups and totals of one signal from its Parquet files (read one file at a time)."""
    if signal == "w2":
        return expected_w2(files, tmp)
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    logs = signal == "logs"
    gcol = "severity_number" if logs else "status_code"
    placed = LOG_PLACED if logs else SPAN_PLACED
    groups, tot = Counter(), Counter()
    tmin, tmax = None, None
    n_parts = 256
    with tempfile.TemporaryDirectory(dir=tmp) as td:
        handles = {}
        try:
            for f in files:
                names = pq.ParquetFile(f).schema_arrow.names
                cols = ["timestamp", "trace_id", "service_name", gcol] + [c for c in placed if c in names]
                if logs:
                    cols += ["logtype"] if "logtype" in names else ["body"]
                if not logs:
                    cols = [c for c in cols if c != "http_route"] + ["duration_ns", "span_attributes"]
                # D-172: in batches of at most 1M rows (the largest XS or S file, read in one batch as before): a
                # tier M file's map or body column joined into one array passes Arrow's 32-bit offset limit. Every
                # count adds up over the batches, and the trace ids reach the partition files in the same order.
                for b in pq.ParquetFile(f).iter_batches(batch_size=BATCH_ROWS, columns=cols):
                    t = pa.Table.from_batches([b])
                    ts = pc.cast(t["timestamp"], pa.int64()).combine_chunks()
                    tot["rows"] += t.num_rows
                    if t.num_rows:
                        mm = pc.min_max(ts)
                        lo, hi = mm["min"].as_py(), mm["max"].as_py()
                        tmin = lo if tmin is None else min(tmin, lo)
                        tmax = hi if tmax is None else max(tmax, hi)
                    day = pc.cast(pc.divide(ts, pa.scalar(DAY_NS, pa.int64())), pa.int64())
                    g = pa.table({"s": t["service_name"], "d": day, "g": t[gcol]}).group_by(["s", "d", "g"]).aggregate(
                        [("s", "count")])
                    for s, d, gv, n in zip(g["s"].to_pylist(), g["d"].to_pylist(), g["g"].to_pylist(),
                                           g["s_count"].to_pylist()):
                        groups[_key(s, _day(int(d) * DAY_NS), "" if gv is None else gv)] += int(n)
                    for c in placed:
                        if not logs and c == "http_route":
                            v = pc.map_lookup(t["span_attributes"].combine_chunks(), "http.route", "first")
                        elif c in names:
                            v = t[c].combine_chunks()
                        else:
                            continue
                        tot[c] += int(pc.sum(pc.and_kleene(pc.is_valid(v), pc.not_equal(v, ""))).as_py() or 0)
                    if logs:      # the generator's own count of access lines (its logtype column), else the body prefix
                        v = t["logtype"].combine_chunks() if "logtype" in names else None
                        m = pc.equal(v, "access") if v is not None else \
                            pc.starts_with(t["body"].combine_chunks(), pattern=ACCESS_PREFIX)
                        tot["access_lines"] += int(pc.sum(pc.fill_null(m, False)).as_py() or 0)
                    if not logs:
                        d = t["duration_ns"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.int64)
                        tot["duration_mod_p"] += int((d % P).sum())
                    tid = t["trace_id"].combine_chunks()
                    tid = tid.filter(pc.and_kleene(pc.is_valid(tid), pc.not_equal(tid, "")))
                    h = _hex64(tid)
                    part = (h >> np.uint64(56)).astype(np.int64)
                    order = np.argsort(part, kind="stable")
                    h, part = h[order], part[order]
                    cuts = np.searchsorted(part, np.arange(n_parts + 1))
                    for p in range(n_parts):
                        a, b = cuts[p], cuts[p + 1]
                        if b > a:
                            if p not in handles:
                                handles[p] = open(os.path.join(td, "p%03d.u64" % p), "ab")
                            handles[p].write(h[a:b].tobytes())
        finally:
            for fh in handles.values():
                fh.close()
        tot["trace_ids"] = _distinct(td, n_parts)
    for c in placed:
        tot.setdefault(c, 0)
    if logs:
        tot.setdefault("access_lines", 0)
    out = {"groups": dict(sorted(groups.items())), "totals": dict(tot)}
    out["totals"]["ts_min_ms"] = (tmin // 10**6) if tmin is not None else None
    out["totals"]["ts_max_ms"] = (tmax // 10**6) if tmax is not None else None
    return out


def expected(ds: dict, signals=("logs", "spans")) -> dict:
    """{signal: {groups, totals}} of a dataset (obench.context.dataset), computed once and kept beside the dataset
    as rowcheck-v1.json. A synthetic dataset without Parquet files (fake environments) gets a stub from its manifest
    row counts."""
    from .context import files_for
    root = ds.get("root") or ""
    man = ds.get("manifest") or {}
    path = os.path.join(root, "rowcheck-v%d.json" % VERSION) if root else None
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        if doc.get("manifest_sha") == _manifest_id(man) and all(s in doc["signals"] for s in signals):
            return doc["signals"]
    files = {s: files_for(ds, s) for s in signals}
    if not all(files.values()) or not all(os.path.exists(f) for fs in files.values() for f in fs):
        return {s: stub(man, s) for s in signals}
    out = {s: expected_signal(files[s], s, tmp=root or None) for s in signals}
    if path:
        tmpf = path + ".tmp"
        with open(tmpf, "w", encoding="utf-8") as f:
            json.dump({"version": VERSION, "manifest_sha": _manifest_id(man), "signals": out}, f, indent=1)
        os.replace(tmpf, path)
    return out


def _manifest_id(man: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(man.get("files") or [], sort_keys=True).encode()).hexdigest()


def stub(man: dict, signal: str) -> dict:
    """Expected values of a synthetic dataset (no Parquet files): the manifest's row count only."""
    n = int(((man.get("checksums") or {}).get(signal) or {}).get("count") or (man.get("rows") or {}).get(signal) or 0)
    return {"groups": {}, "totals": {"rows": n}, "synthetic": True}


# ------------------------------------------------------------------ readings (systems)
def ch_sql(db: str, system: str, signal: str) -> dict:
    """The ClickHouse statements of the reading of one schema (obench.chschema) and signal."""
    from . import chschema
    t = "%s.%s" % (db, chschema.table(system, signal))
    if signal == "w2":                           # D-308
        return {"groups": "SELECT container, toString(toDate(timestamp)), level, count() FROM %s GROUP BY 1, 2, 3" % t,
                "totals": "SELECT count(), uniqExactIf(trace_id, trace_id != ''), toUnixTimestamp64Milli(min(timestamp)), "
                          "toUnixTimestamp64Milli(max(timestamp)), sum(bytes %% 1000003), countIf(http_status >= 500) "
                          "FROM %s" % t,
                "totals_names": list(W2_TOTALS)}
    if signal == "logs":
        return {"groups": "SELECT ServiceName, toString(toDate(Timestamp)), toString(SeverityNumber), count() FROM %s "
                          "GROUP BY 1, 2, 3" % t,
                "totals": "SELECT count(), uniqExactIf(TraceId, TraceId != ''), toUnixTimestamp64Milli(min(Timestamp)), "
                          "toUnixTimestamp64Milli(max(Timestamp)), countIf(startsWith(Body, '%s')) FROM %s"
                          % (ACCESS_PREFIX, t),
                "totals_names": ["rows", "trace_ids", "ts_min_ms", "ts_max_ms"] + list(LOG_PLACED) + ["access_lines"]}
    return {"groups": "SELECT ServiceName, toString(toDate(Timestamp)), toString(StatusCode), count() FROM %s "
                      "GROUP BY 1, 2, 3" % t,
            "totals": "SELECT count(), uniqExactIf(TraceId, TraceId != ''), toUnixTimestamp64Milli(min(Timestamp)), "
                      "toUnixTimestamp64Milli(max(Timestamp)), sum(Duration %% 1000003), "
                      "countIf(SpanAttributes['http.route'] != '') FROM %s" % t,
            "totals_names": ["rows", "trace_ids", "ts_min_ms", "ts_max_ms", "duration_mod_p"] + list(SPAN_PLACED)}


def read_ch(env: dict, system: str, signal: str, db: str | None = None) -> dict:
    """The reading of one schema's table; db: another database with the same schema (a scratch load)."""
    from .backends.chhttp import ChHttp
    from .chschema import database_for
    from .env import names
    h = ChHttp(env)
    db = db or database_for(names(env), system, signal)
    q = ch_sql(db, system, signal)
    groups = {_key(s, d, g): int(n) for s, d, g, n in h.query(q["groups"], timeout_s=1800)["rows"]}
    row = h.query(q["totals"], timeout_s=1800)["rows"][0]
    return {"groups": dict(sorted(groups.items())), "database": db, "system": system,
            "totals": {k: (int(v) if v is not None else None) for k, v in zip(q["totals_names"], row)}}


def attr_path(path: str) -> str:
    """A PPL reference to an attribute map key (`map.key` with the key as captured): the map path unquoted and the
    key in its own backticks, `resource.attributes.`service.name`` (the maps are disable_objects objects, D-163)."""
    for head in ("resource.attributes", "events.attributes", "span_attributes", "resource_attributes", "attributes"):
        if path.startswith(head + "."):
            return "%s.`%s`" % (head, path[len(head) + 1:])
    return "`%s`" % path


def os_ppl(index: str, signal: str) -> dict:
    """The PPL statements of the OS-OPT reading of one index (the optimized engine has no _count or _search)."""
    a = attr_path
    if signal == "w2":                           # D-308
        return {"groups": "source=%s | stats count() as n by span(timestamp, 1d) as day, container, level" % index,
                "group_cols": ("container", "day", "level"),
                "totals": "source=%s | eval b = bytes %% 1000003, e = if(http_status >= 500, 1, 0) | stats count() as "
                          "rows, min(timestamp) as tmin, max(timestamp) as tmax, sum(b) as bytes_mod_p, sum(e) as "
                          "status_5xx" % index,
                "trace_ids": "source=%s | where trace_id != '' | stats count() as c by trace_id | stats count() as n"
                             % index}
    if signal == "logs":
        # a map key grouped by `stats` is named first, so its column has the plain dotted name
        return {"groups": "source=%s | eval `resource.attributes.service.name` = %s | stats count() as n by "
                          "span(`@timestamp`, 1d) as day, `resource.attributes.service.name`, `severity.number`"
                          % (index, a("resource.attributes.service.name")),
                "group_cols": ("resource.attributes.service.name", "day", "severity.number"),
                "totals": "source=%s | eval acc = if(like(body, '%s%%'), 1, 0) | stats count() as rows, "
                          "min(`@timestamp`) as tmin, max(`@timestamp`) as tmax, sum(acc) as access_lines"
                          % (index, ACCESS_PREFIX),
                "trace_ids": "source=%s | where traceId != '' | stats count() as c by traceId | stats count() as n"
                             % index}
    return {"groups": "source=%s | stats count() as n by span(timestamp, 1d) as day, service_name, status_code"
                      % index,
            "group_cols": ("service_name", "day", "status_code"),
            "totals": "source=%s | eval d = duration_ns %% 1000003 | stats count() as rows, min(timestamp) as tmin, "
                      "max(timestamp) as tmax, sum(d) as duration_mod_p, count(%s) as http_route"
                      % (index, a("span_attributes.http.route")),
            "trace_ids": "source=%s | where trace_id != '' | stats count() as c by trace_id | stats count() as n"
                         % index}


def _ms(ts) -> int | None:
    """Epoch milliseconds of a PPL timestamp, the sub-millisecond digits dropped (as the expected value floors)."""
    import re
    from .rules import norm
    if ts in (None, ""):
        return None
    if isinstance(ts, (int, float)):
        return int(ts)
    return norm(re.sub(r"(\.\d{3})\d+", r"\1", str(ts)))


HEX = "0123456789abcdef"
MAX_PREFIX = 3          # D-178: 16, 256, then 4096 partitions at most


class RowCheckUnreadable(RuntimeError):
    """A row check query that OS-OPT did not answer. `info`: the query, its HTTP status and the error text as the
    client got them (D-178)."""

    def __init__(self, msg, info=None):
        super().__init__(msg, info)
        self.info = dict(info or {})

    def __str__(self):
        return str(self.args[0]) if self.args else ""


def refused(r) -> bool:
    """A query refused for memory (a 429 or a circuit breaker): answered by a smaller one (D-178)."""
    e = str(getattr(r, "error", "") or "").lower()
    return getattr(r, "http_status", None) == 429 or "circuit" in e or "native memory allocation rejected" in e


def trace_field(signal: str) -> str:
    return "traceId" if signal == "logs" else "trace_id"       # spans and w2: trace_id


def os_trace_partition(index: str, signal: str, prefix: str) -> str:
    """D-178: the distinct trace ids of one partition, the trace ids whose first len(prefix) hex digits (any case, as
    the Parquet side reads them) are `prefix`, and the rows they hold."""
    f = trace_field(signal)
    return ("source=%s | where %s != '' and lower(substring(%s, 1, %d)) = '%s' | stats count() as c by %s | "
            "stats count() as n, sum(c) as rows" % (index, f, f, len(prefix), prefix, f))


def os_trace_rows(index: str, signal: str) -> str:
    f = trace_field(signal)
    return "source=%s | where %s != '' | stats count() as rows" % (index, f)


def trace_ids_os(run_query, index: str, signal: str, single: str) -> tuple:
    """(distinct trace ids, record) of one index. The single query first, as at XS and S; when it is refused for
    memory (D-178: one query over a tier M index of 1B rows), the trace ids are counted in disjoint partitions by
    their leading hex digits, each refused partition split again by one more digit (up to MAX_PREFIX), and summed.
    The partitions cover every non-empty trace id: their rows must add up to the rows with a trace id, else the
    reading is refused. `run_query(text, tag)` -> result (ok, rows, http_status, error)."""
    r = run_query(single, "trace_ids")
    if r.ok:
        return (int(r.rows[0][0]) if r.rows else 0), {"queries": 1, "partitioned": False}
    if not refused(r):
        raise RowCheckUnreadable("row check on %s (trace_ids): %s" % (index, r.error),
                                 {"query": single, "http_status": r.http_status, "error": r.error})
    rec = {"partitioned": True, "queries": 1, "single_refused": {"http_status": r.http_status,
                                                                    "error": str(r.error)[:300]},
           "partitions": {}, "split": []}
    todo, n, rows = list(HEX), 0, 0
    while todo:
        p = todo.pop(0)
        q = os_trace_partition(index, signal, p)
        t0 = time.monotonic()
        x = run_query(q, "trace_ids-%s" % p)
        rec["queries"] += 1
        if x.ok:
            v = dict(zip(x.columns, x.rows[0])) if x.rows else {"n": 0, "rows": 0}
            rec["partitions"][p] = {"n": int(v.get("n") or 0), "rows": int(v.get("rows") or 0),
                                    "s": round(time.monotonic() - t0, 2)}
            n += rec["partitions"][p]["n"]
            rows += rec["partitions"][p]["rows"]
            continue
        if refused(x) and len(p) < MAX_PREFIX:
            rec["split"].append(p)
            todo = [p + h for h in HEX] + todo
            continue
        raise RowCheckUnreadable("row check on %s (trace_ids, partition %s): %s" % (index, p, x.error),
                                 {"query": q, "http_status": x.http_status, "error": x.error})
    cq = os_trace_rows(index, signal)
    c = run_query(cq, "trace_rows")
    rec["queries"] += 1
    if not c.ok:
        raise RowCheckUnreadable("row check on %s (trace_rows): %s" % (index, c.error),
                                 {"query": cq, "http_status": c.http_status, "error": c.error})
    total = int(c.rows[0][0]) if c.rows else 0
    rec.update(rows_with_trace=total, rows_in_partitions=rows)
    if rows != total:
        raise RowCheckUnreadable("row check on %s (trace_ids): the partitions hold %d rows, the index %d rows with a "
                                 "trace id (a trace id outside the hex digits)" % (index, rows, total),
                                 {"query": cq, "http_status": c.http_status, "error": None})
    return n, rec


RETRY_TRIES = 2
RETRY_WAIT_S = 30.0

# D-420: on a general-engine domain (obench.osgen) a whole-index scripted aggregation over 100M rows runs past the
# engine's one-minute search timeout and a distinct count of a whole index's trace ids past the five-minute request
# limit, so the same values are read in pieces that each stay well inside them: the totals per hour of the signal's
# time field (summed; the pieces' rows must add up to the index's rows), the trace ids in prefix partitions sized
# from the rows with a trace id (GEN_PART_ROWS per partition) through a prefix filter the engine answers from the
# keyword's terms. An OPTIMIZED domain is read as before.
GEN_WINDOW_S = 3600
GEN_PART_ROWS = 400_000
# D-440: a general-engine search that runs past that timeout answers HTTP 200 with what it had read by then (seen at
# tier M: hourly totals windows of ~6M rows missed 2,963,632 of 1,001,747,257 rows). Each window's reading is therefore
# checked against the window's own row count, a plain count the engine answers from the index, and a window whose
# reading misses rows is read again as GEN_SPLIT equal parts, down to GEN_MIN_WINDOW_S. The day groups, read over the
# whole index in one statement, are read the same way per window when they do not add up to the index's rows.
GEN_SPLIT = 6
GEN_MIN_WINDOW_S = 60
TIME_FIELD = {"logs": "`@timestamp`", "spans": "timestamp", "w2": "timestamp"}


def is_gen(env: dict | None) -> bool:
    return str(((env or {}).get("os") or {}).get("engine_mode") or "").upper() == "GENERAL"


def gen_depth(rows_with_trace: int) -> int:
    """Hex digits of the first trace-id partitions: the fewest that keep GEN_PART_ROWS rows or fewer per partition."""
    d = 1
    while d < MAX_PREFIX and rows_with_trace / (16 ** d) > GEN_PART_ROWS:
        d += 1
    return d


def os_trace_partition_gen(index: str, signal: str, prefix: str) -> str:
    """D-420: one prefix partition of the trace ids on a general-engine domain: a like() prefix, which the engine
    answers through the keyword's terms (a case-insensitive prefix; the generated ids are lower-case hex, and the
    partitions' rows are checked against the rows with a trace id)."""
    f = trace_field(signal)
    return ("source=%s | where %s != '' and like(%s, '%s%%') | stats count() as c by %s | "
            "stats count() as n, sum(c) as rows" % (index, f, f, prefix, f))


def os_window(text: str, signal: str, a: str, b: str) -> str:
    """A totals statement restricted to [a, b) of the signal's time field."""
    head, rest = text.split(" | ", 1)
    f = TIME_FIELD[signal]
    return "%s | where %s >= '%s' and %s < '%s' | %s" % (head, f, a, f, b, rest)


def _iso_s(ms: int) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def trace_ids_gen(run_query, index: str, signal: str) -> tuple:
    """(distinct trace ids, record) of one index on a general-engine domain (D-420)."""
    cq = os_trace_rows(index, signal)
    c = run_query(cq, "trace_rows")
    if not c.ok:
        raise RowCheckUnreadable("row check on %s (trace_rows): %s" % (index, c.error),
                                 {"query": cq, "http_status": c.http_status, "error": c.error})
    total = int(c.rows[0][0]) if c.rows else 0
    depth = gen_depth(total)
    rec = {"partitioned": True, "engine": "general", "queries": 1, "depth": depth, "partitions": {}, "split": []}
    todo, n, rows = ["".join(x) for x in _prefixes(depth)], 0, 0
    while todo:
        p = todo.pop(0)
        q = os_trace_partition_gen(index, signal, p)
        t0 = time.monotonic()
        x = run_query(q, "trace_ids-%s" % p)
        rec["queries"] += 1
        if x.ok:
            v = dict(zip(x.columns, x.rows[0])) if x.rows else {"n": 0, "rows": 0}
            rec["partitions"][p] = {"n": int(v.get("n") or 0), "rows": int(v.get("rows") or 0),
                                    "s": round(time.monotonic() - t0, 2)}
            n += rec["partitions"][p]["n"]
            rows += rec["partitions"][p]["rows"]
            continue
        if len(p) < MAX_PREFIX:              # any failure of a piece is answered by smaller pieces
            rec["split"].append({"prefix": p, "http_status": x.http_status, "error": str(x.error)[:200]})
            todo = [p + h for h in HEX] + todo
            continue
        raise RowCheckUnreadable("row check on %s (trace_ids, partition %s): %s" % (index, p, x.error),
                                 {"query": q, "http_status": x.http_status, "error": x.error})
    rec.update(rows_with_trace=total, rows_in_partitions=rows)
    if rows != total:
        raise RowCheckUnreadable("row check on %s (trace_ids): the partitions hold %d rows, the index %d rows with a "
                                 "trace id (a trace id outside the hex digits)" % (index, rows, total),
                                 {"query": cq, "http_status": c.http_status, "error": None})
    return n, rec


def _prefixes(depth: int):
    import itertools
    return itertools.product(HEX, repeat=depth)


def os_window_count(index: str, signal: str, a: str, b: str) -> str:
    """D-440: the plain row count of [a, b) of the signal's time field."""
    f = TIME_FIELD[signal]
    return "source=%s | where %s >= '%s' and %s < '%s' | stats count() as rows" % (index, f, a, f, b)


def gen_windows(run, index: str, signal: str, lo: int, hi: int, text: str, rows_of, rec: dict, tag: str):
    """D-440: the readings of `text` over [lo, hi] in windows of GEN_WINDOW_S, each restricted to its window and
    checked against the window's own row count; a window whose reading holds fewer (or more) rows is read again as
    GEN_SPLIT equal parts (recorded in rec["split"]), down to GEN_MIN_WINDOW_S. Yields each complete reading."""
    step0 = GEN_WINDOW_S * 1000
    t = lo // step0 * step0
    todo = []
    while t <= hi:
        todo.append((t, t + step0))
        t += step0
    while todo:
        t, u = todo.pop(0)
        a, b = _iso_s(t), _iso_s(u)
        c = run(os_window_count(index, signal, a, b), "%s-count-%d" % (tag, rec["windows"]))
        want = int(c.rows[0][0] or 0) if c.rows else 0
        rec["windows"] += 1
        if not want:
            continue
        q = os_window(text, signal, a, b)
        w = run(q, "%s-%d" % (tag, rec["windows"]))
        got = rows_of(w)
        if got == want:
            yield w
            continue
        step = (u - t) // GEN_SPLIT
        if step < GEN_MIN_WINDOW_S * 1000:
            raise RowCheckUnreadable("row check on %s (%s): the window %s to %s holds %d rows, its reading %d" % (
                index, tag, a, b, want, got), {"query": q, "http_status": getattr(w, "http_status", None),
                                               "error": None})
        rec.setdefault("split", []).append({"read": tag, "from": a, "to": b, "rows": want, "rows_read": got})
        todo = [(t + i * step, u if i == GEN_SPLIT - 1 else t + (i + 1) * step) for i in range(GEN_SPLIT)] + todo


def _first_row(r) -> dict:
    return dict(zip(r.columns, r.rows[0])) if r.rows else {}


def bounds_gen(run, index: str, signal: str) -> tuple:
    f = TIME_FIELD[signal]
    bv = _first_row(run("source=%s | stats count() as rows, min(%s) as tmin, max(%s) as tmax" % (index, f, f),
                        "bounds"))
    return int(bv.get("rows") or 0), _ms(bv.get("tmin")), _ms(bv.get("tmax"))


def totals_gen(run, index: str, signal: str, text: str) -> tuple:
    """D-420: the totals of one index on a general-engine domain, read per window of its time field (gen_windows,
    D-440) and combined (rows and sums added, min and max kept); the windows must hold the index's rows.
    -> (values, record)."""
    rows, lo, hi = bounds_gen(run, index, signal)
    out = {"rows": 0}
    rec = {"windows": 0, "window_s": GEN_WINDOW_S, "rows": rows, "lo": lo, "hi": hi}
    if rows:
        for w in gen_windows(run, index, signal, lo, hi, text, lambda r: int(_first_row(r).get("rows") or 0), rec,
                             "totals"):
            v = _first_row(w)
            for k, x in v.items():
                if k == "tmin":
                    out[k] = x if out.get(k) is None or (x is not None and _ms(x) < _ms(out[k])) else out[k]
                elif k == "tmax":
                    out[k] = x if out.get(k) is None or (x is not None and _ms(x) > _ms(out[k])) else out[k]
                else:
                    out[k] = (out.get(k) or 0) + int(x or 0)
    if out["rows"] != rows:
        raise RowCheckUnreadable("row check on %s (totals): the hourly windows hold %d rows, the index %d" % (
            index, out["rows"], rows), {"query": text, "http_status": None, "error": None})
    return out, rec


def retryable(r) -> bool:
    """A failed OS-OPT reading the engine itself marks retryable (HTTP 503, `"retryable": true`), or (D-461) one that
    got no HTTP answer because the connection failed (the backend's error starts with `connection:`, e.g. the domain
    closed it without a response). A timeout is not retried."""
    e = str(getattr(r, "error", "") or "")
    if getattr(r, "http_status", None) is None and e.startswith("connection:"):
        return True
    return getattr(r, "http_status", None) == 503 and re.search(r'"retryable"\s*:\s*true', e) is not None


def read_os(env: dict, index: str, signal: str, backend=None, sleep=time.sleep) -> dict:
    from .backends.ppl import PplBackend
    be = backend or PplBackend(env)
    retries = []
    q = os_ppl(index, signal)

    def query(text, tag):
        # D-304: a reading the engine answers 503 with `"retryable": true` (a node dropped the query stream under
        # memory pressure; nothing restarted) is read again after RETRY_WAIT_S, at most RETRY_TRIES times; D-461: so
        # is a reading whose connection closed with no HTTP answer. The attempts are recorded. Every other failure
        # is final at once.
        for k in range(RETRY_TRIES + 1):
            r = be.execute(text, timeout_s=1800, query_id="rowcheck-%s-%s" % (index, tag))
            if r.ok or not retryable(r) or k == RETRY_TRIES:
                return r
            retries.append({"tag": tag, "http_status": r.http_status, "error": str(r.error)[:300]})
            sleep(RETRY_WAIT_S)

    def run(text, tag):
        r = query(text, tag)
        if not r.ok:
            raise RowCheckUnreadable("row check on %s (%s): %s" % (index, tag, r.error),
                                     {"query": text, "http_status": r.http_status, "error": r.error})
        return r
    def add_groups(r, groups):
        ci = {c: r.columns.index(c) for c in list(q["group_cols"]) + ["n"]}
        for row in r.rows:
            s, d, g = (row[ci[c]] for c in q["group_cols"])
            groups[_key(s, str(d)[:10], "" if g is None else int(g) if signal == "logs" else g)] += int(row[ci["n"]])
        return groups
    groups = add_groups(run(q["groups"], "groups"), Counter())
    gen = is_gen(env)
    if gen:                                   # D-420
        v, wrec = totals_gen(run, index, signal, q["totals"])
        if sum(groups.values()) != wrec["rows"]:
            # D-440: the whole-index groups reading missed rows (a search past the engine's time limit): read per window
            wrec["groups_whole_index"] = sum(groups.values())
            groups, grec = Counter(), {"windows": 0}
            for w in gen_windows(run, index, signal, wrec["lo"], wrec["hi"], q["groups"],
                                 lambda r: sum(int(x[r.columns.index("n")] or 0) for x in r.rows), grec, "groups"):
                add_groups(w, groups)
            wrec["groups_read"] = grec
            if sum(groups.values()) != wrec["rows"]:
                raise RowCheckUnreadable("row check on %s (groups): the windows hold %d rows, the index %d" % (
                    index, sum(groups.values()), wrec["rows"]), {"query": q["groups"], "http_status": None,
                                                                 "error": None})
    else:
        t = run(q["totals"], "totals")
        v = dict(zip(t.columns, t.rows[0]))
    tot = {"rows": int(v["rows"]), "ts_min_ms": _ms(v.get("tmin")), "ts_max_ms": _ms(v.get("tmax"))}
    for c in (LOG_PLACED if signal == "logs" else SPAN_PLACED if signal == "spans" else ()):
        tot[c] = int(v.get(c) or 0)
    if signal == "w2":
        tot["bytes_mod_p"] = int(v.get("bytes_mod_p") or 0)
        tot["status_5xx"] = int(v.get("status_5xx") or 0)
    elif signal == "spans":
        tot["duration_mod_p"] = int(v.get("duration_mod_p") or 0)
    else:
        tot["access_lines"] = int(v.get("access_lines") or 0)
    if gen:
        tot["trace_ids"], trec = trace_ids_gen(query, index, signal)
    else:
        tot["trace_ids"], trec = trace_ids_os(query, index, signal, q["trace_ids"])
    out = {"groups": dict(sorted(groups.items())), "index": index, "totals": tot}
    if gen:
        out["totals_read"] = wrec             # D-420: how the totals were read (not compared)
    if trec.get("partitioned"):
        out["trace_ids_read"] = trec          # D-178: how the count was read (not compared)
    if retries:
        out["retries"] = retries              # D-304: readings repeated after a retryable 503 (not compared)
    return out


# ------------------------------------------------------------------ comparison
def compare(exp: dict, got: dict) -> tuple:
    """(equal, diff) of one signal's reading against the expected values. A synthetic stub compares its totals only."""
    diff = {}
    if not exp.get("totals"):                  # D-149: nothing expected is nothing checked
        diff["totals"] = {"expected": None, "got": got.get("totals"), "error": "no expected totals"}
    for k, v in (exp.get("totals") or {}).items():
        g = (got.get("totals") or {}).get(k)
        if g != v:
            diff["totals." + k] = {"expected": v, "got": g}
    if not exp.get("synthetic"):
        eg, gg = exp.get("groups") or {}, got.get("groups") or {}
        bad = sorted(k for k in set(eg) | set(gg) if eg.get(k) != gg.get(k))
        if bad:
            diff["groups"] = {"differ": len(bad), "first": [{"group": k, "expected": eg.get(k), "got": gg.get(k)}
                                                           for k in bad[:10]]}
    return (not diff), diff


def check_systems(env: dict, root: str, manifest: dict, items: list) -> dict:
    """G-03 for the experiments and the engine-side end-to-end run: items [(system, loader, target)] against the
    dataset in `root` (its Parquet files and manifest)."""
    exp = expected({"root": root, "manifest": manifest}, ("logs", "spans"))
    checks = []
    for system, loader, target in items:
        try:
            got = loader.row_check(env, target, exp[target])
            ok, diff = compare(exp[target], got)
            checks.append({"system": system, "target": target, "equal": ok, "diff": diff, "engine": got})
        except Exception as e:  # noqa: BLE001  a failed reading is a failed check
            checks.append({"system": system, "target": target, "equal": False,
                           "error": "%s: %s" % (type(e).__name__, str(e)[:300])})
    g = gate(checks)
    g["results"] = checks
    return g


def gate(checks: list) -> dict:
    """G-03 over a set of readings: [{system, target, equal, diff, error}]."""
    out = {"gate": "G-03", "pass": bool(checks), "checks": []}     # D-149: no reading is no pass
    for c in checks:
        ok = bool(c.get("equal")) and not c.get("error")
        out["checks"].append({"system": c.get("system"), "target": c.get("target"), "ok": ok,
                              "diff": c.get("diff") or {}, "error": c.get("error")})
        out["pass"] &= ok
    return out


def with_unmapped(ok: bool, diff: dict, unmapped: dict | None) -> tuple:
    """D-142: a load that left attribute keys without an OS-OPT field holds other data than the other systems, so
    the row check fails with the keys and their counts, whatever the counts and totals say."""
    if not unmapped:
        return ok, diff
    diff = dict(diff or {})
    diff["unmapped"] = {"expected": 0, "got": sum(unmapped.values()), "keys": dict(sorted(unmapped.items()))}
    return False, diff
