# SPDX-License-Identifier: Apache-2.0
"""Phase telemetry (Telemetry contract) for both systems, written as Parquet under <out_dir>/telemetry/.

  os_nodes_stats.parquet   OS-OPT `_nodes/stats` polled every 1 s from the client (long format: t, node, metric, value)
  os_poll.parquet          one row per poll (status, call time) to show the poller's own cost and gaps
  hostmon.parquet          1 s host samples of every EC2 host (CH nodes and clients), read from the run's S3 prefix
  ch_<table>.parquet       ClickHouse system.metric_log, asynchronous_metric_log, query_log of the phase window, and
                           system.parts / system.merges snapshots at stop, per node (column `node`)
  cloudwatch.parquet       AWS/ES metrics of the domain, 60 s period (pull_cloudwatch; CloudWatch lags a few minutes,
                           so it is usually called once after a round)
  coverage.json            samples expected vs present per source, largest gap, the host monitor's read error (G-10)
"""
from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

OS_STATS_PATH = "/_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker,http"
KEEP = ("os.cpu.percent", "os.cpu.load_average.1m", "os.mem.used_percent", "os.mem.free_in_bytes",
        "jvm.mem.heap_used_percent", "jvm.mem.heap_used_in_bytes", "jvm.uptime_in_millis",
        "process.cpu.percent", "fs.total.available_in_bytes", "indices.search.query_total",
        "indices.search.query_time_in_millis", "indices.search.query_current", "indices.indexing.index_total",
        "indices.indexing.index_time_in_millis", "indices.refresh.total", "indices.merges.current",
        "indices.segments.count", "indices.store.size_in_bytes", "indices.docs.count",
        "http.current_open", "http.total_opened")       # D-279: each node's open and opened HTTP connections
KEEP_PREFIX = ("jvm.gc.collectors.", "fs.io_stats.total.", "thread_pool.", "breakers.")
KEEP_SUFFIX = ("collection_count", "collection_time_in_millis", "operations", "read_kilobytes", "write_kilobytes",
               "read_operations", "write_operations", "io_time_in_millis", ".queue", ".rejected", ".active",
               ".completed", "estimated_size_in_bytes", "tripped")
CH_LOGS = {"metric_log": "event_time", "asynchronous_metric_log": "event_time", "query_log": "event_time"}


def flatten_stats(d, prefix=""):
    for k, v in d.items():
        p = f"{prefix}{k}"
        if isinstance(v, dict):
            yield from flatten_stats(v, p + ".")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            if p in KEEP or (p.startswith(KEEP_PREFIX) and p.endswith(KEEP_SUFFIX)):
                yield p, float(v)


class _Rows:
    """Column buffers flushed to one Parquet file in row groups, so memory stays bounded on long phases."""

    def __init__(self, path, schema):
        self.path, self.schema = path, schema
        self.cols = {f.name: [] for f in schema}
        self.writer = None
        self.n = 0

    def add(self, **kw):
        for k in self.cols:
            self.cols[k].append(kw.get(k))
        self.n += 1
        if len(self.cols[self.schema[0].name]) >= 200_000:
            self.flush()

    def flush(self):
        if not self.cols[self.schema[0].name]:
            return
        t = pa.table({k: pa.array(v, type=self.schema.field(k).type) for k, v in self.cols.items()}, schema=self.schema)
        if self.writer is None:
            self.writer = pq.ParquetWriter(self.path, self.schema, compression="zstd")
        self.writer.write_table(t)
        self.cols = {f.name: [] for f in self.schema}

    def close(self):
        self.flush()
        if self.writer is not None:
            self.writer.close()


class EngTelemetry:
    def __init__(self, interval_s: float = 1.0, ch_logs: bool = True, hostmon: bool = True, os_stats: bool = True):
        self.interval_s, self.ch_logs, self.hostmon, self.os_stats = interval_s, ch_logs, hostmon, os_stats
        self._thread = None

    def start(self, env: dict, out_dir: str) -> None:
        self.env = env
        self.dir = Path(out_dir) / "telemetry"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self._stop = threading.Event()
        self.stats = _Rows(self.dir / "os_nodes_stats.parquet", pa.schema(
            [("t", pa.float64()), ("node_id", pa.string()), ("node", pa.string()), ("metric", pa.string()),
             ("value", pa.float64())]))
        self.polls = _Rows(self.dir / "os_poll.parquet", pa.schema(
            [("t", pa.float64()), ("status", pa.int32()), ("call_ms", pa.float64()), ("nodes", pa.int32())]))
        if self.os_stats and (env.get("os", {}).get("domain") or env.get("os", {}).get("external")):
            self._thread = threading.Thread(target=self._poll, daemon=True)
            self._thread.start()

    def _poll(self):
        from ..backends.ppl import os_http
        http = os_http(self.env)
        nxt = time.monotonic()
        while not self._stop.is_set():
            t = time.time()
            m0 = time.monotonic()
            code, j = http.json("GET", OS_STATS_PATH, timeout_s=5)
            call_ms = (time.monotonic() - m0) * 1e3
            nodes = (j or {}).get("nodes") or {}
            for nid, n in nodes.items():
                for k, v in flatten_stats(n):
                    self.stats.add(t=t, node_id=nid, node=n.get("name"), metric=k, value=v)
            self.polls.add(t=t, status=code, call_ms=call_ms, nodes=len(nodes))
            nxt += self.interval_s
            self._stop.wait(max(0.0, nxt - time.monotonic()))

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        self.t1 = time.time()
        self.stats.close()
        self.polls.close()
        cov = {"t0": self.t0, "t1": self.t1, "os_polls": self.polls.n,
               "os_polls_expected": int((self.t1 - self.t0) / self.interval_s)}
        if self.ch_logs and self.env.get("ch", {}).get("hosts"):
            cov["ch"] = self._ch_logs()
        if self.hostmon:
            try:
                cov["hostmon"] = self._hostmon()
            except Exception as e:  # noqa: BLE001  G-10 fails the unit on it; the collectors' window is still recorded
                cov["hostmon"] = {"error": "%s: %s" % (type(e).__name__, str(e)[:300])}
        (self.dir / "coverage.json").write_text(json.dumps(cov, indent=1))

    def _ch_logs(self):
        from ..backends.chhttp import ChHttp
        h = ChHttp(self.env)
        lo, hi = int(self.t0), int(self.t1) + 1
        out = {}
        for host in h.hosts:
            node = host.split(".")[0]
            try:
                h.command("SYSTEM FLUSH LOGS", host=host)
            except RuntimeError as e:
                out[node] = {"error": str(e)[:300]}
                continue
            for table, col in CH_LOGS.items():
                sql = (f"SELECT '{node}' AS node, * FROM system.{table} WHERE {col} >= toDateTime({lo}) "
                       f"AND {col} <= toDateTime({hi}) FORMAT Parquet")
                self._ch_parquet(h, host, sql, f"ch_{table}_{node}.parquet", out, node, table)
            for table in ("parts", "merges"):
                cols = ("database, table, partition, name, active, rows, bytes_on_disk, data_compressed_bytes, "
                        "data_uncompressed_bytes, modification_time" if table == "parts" else "*")
                where = "WHERE database NOT IN ('system')" if table == "parts" else ""
                self._ch_parquet(h, host, f"SELECT '{node}' AS node, {cols} FROM system.{table} {where} FORMAT Parquet",
                                 f"ch_{table}_{node}.parquet", out, node, table)
        return out

    def _ch_parquet(self, h, host, sql, fname, out, node, table):
        try:
            b = h.raw(sql, host=host)
            (self.dir / fname).write_bytes(b)
            rows = pq.read_metadata(io.BytesIO(b)).num_rows if b else 0
            out.setdefault(node, {})[table] = rows
        except Exception as e:  # keep the other sources
            out.setdefault(node, {})[table] = f"error: {str(e)[:200]}"

    def _hostmon(self, settle_s: float = 12.0):
        import boto3
        time.sleep(settle_s)   # the sampler uploads each closed 10 s chunk
        s3 = boto3.client("s3", region_name=self.env["region"])
        # the hosts upload under the deployment's run id; the conductor's lane env carries its own run id
        prefix = f"runs/{self.env.get('deploy_run_id') or self.env['run_id']}/hostmon/"
        rows, cov = [], {}
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=self.env["bucket"], Prefix=prefix):
            for o in page.get("Contents", []):
                stem = o["Key"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
                try:
                    start = int(stem.rsplit("-", 1)[1])
                except (IndexError, ValueError):
                    continue
                if start + 10 < self.t0 or start > self.t1:
                    continue
                body = s3.get_object(Bucket=self.env["bucket"], Key=o["Key"])["Body"].read().decode()
                for line in body.splitlines():
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if self.t0 <= r["t"] <= self.t1:
                        rows.append(r)
                        cov[r["host"]] = cov.get(r["host"], 0) + 1
        if rows:
            keys = sorted({k for r in rows for k in r})
            t = pa.table({k: [r.get(k) for r in rows] for k in keys})
            pq.write_table(t, self.dir / "hostmon.parquet", compression="zstd")
            clients = {c.get("name") for c in self.env.get("clients") or [] if isinstance(c, dict)}
            for name in sorted(clients & set(cov)):        # G-06 reads client*.parquet (cpu_pct per sample)
                sub = [r for r in rows if r.get("host") == name]
                pq.write_table(pa.table({k: [r.get(k) for r in sub] for k in keys}),
                               self.dir / f"client-{name}.parquet", compression="zstd")
        return {"samples": cov, "expected_per_host": int(self.t1 - self.t0)}


def pull_cloudwatch(env: dict, t0: float, t1: float, out_dir: str, period: int = 60) -> dict:
    import datetime as dt

    import boto3
    if env["os"].get("external"):
        # D-171: the domain's AWS/ES metrics are in its owner's account
        return {"metrics": 0, "datapoints": 0, "names": 0,
                "na": "n/a: external OpenSearch domain, its CloudWatch metrics are not in this account"}
    cw = boto3.client("cloudwatch", region_name=env["region"])
    dims = [{"Name": "DomainName", "Value": env["os"]["domain"]}, {"Name": "ClientId", "Value": env["account"]}]
    metrics = []
    for page in cw.get_paginator("list_metrics").paginate(Namespace="AWS/ES", Dimensions=dims):
        metrics += page["Metrics"]
    rows = {"metric": [], "dimensions": [], "t": [], "value": []}
    start = dt.datetime.fromtimestamp(t0 - period, dt.timezone.utc)
    end = dt.datetime.fromtimestamp(t1 + period, dt.timezone.utc)
    for i in range(0, len(metrics), 500):
        batch = metrics[i:i + 500]
        qs = [{"Id": f"m{j}", "MetricStat": {"Metric": m, "Period": period, "Stat": "Average"}, "ReturnData": True}
              for j, m in enumerate(batch)]
        token = None
        while True:
            kw = {"MetricDataQueries": qs, "StartTime": start, "EndTime": end}
            if token:
                kw["NextToken"] = token
            r = cw.get_metric_data(**kw)
            for res in r["MetricDataResults"]:
                m = batch[int(res["Id"][1:])]
                dj = json.dumps({d["Name"]: d["Value"] for d in m["Dimensions"]}, sort_keys=True)
                for ts, v in zip(res["Timestamps"], res["Values"]):
                    rows["metric"].append(m["MetricName"])
                    rows["dimensions"].append(dj)
                    rows["t"].append(ts.timestamp())
                    rows["value"].append(float(v))
            token = r.get("NextToken")
            if not token:
                break
    d = Path(out_dir) / "telemetry"
    d.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(rows), d / "cloudwatch.parquet", compression="zstd")
    return {"metrics": len(metrics), "datapoints": len(rows["t"]),
            "names": len({m["MetricName"] for m in metrics})}
