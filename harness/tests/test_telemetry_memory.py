# SPDX-License-Identifier: Apache-2.0
"""saturation.Telemetry reads only the node metrics it uses from os_nodes_stats.parquet. A 5 h hold writes about
40M rows there (one per node, metric and second); building every row as a Python dict took more memory than the client
host has, after the unit had already measured everything."""
import os
import tracemalloc

import pyarrow as pa
import pyarrow.parquet as pq

from obench import saturation

NODES = ("n1", "n2", "n3")
OTHER = ["jvm.mem.heap_used_percent", "indices.indexing.index_total", "fs.total.free_in_bytes",
         "thread_pool.write.queue", "os.mem.used_percent"] * 13          # 65 metrics the saturation record never reads
USED = ["os.cpu.percent", "thread_pool.search.queue", "thread_pool.search.rejected"]


def _write(ad, seconds):
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    t, node, metric, value = [], [], [], []
    for s in range(seconds):
        for n in NODES:
            for k, m in enumerate(USED + OTHER):
                t.append(1.7e9 + s)
                node.append(n)
                metric.append(m)
                value.append(float(s % 97 + k))
    pq.write_table(pa.table({"t": t, "node": node, "metric": metric, "value": value,
                             "host": ["h"] * len(t)}),
                   os.path.join(ad, "telemetry", "os_nodes_stats.parquet"), row_group_size=100_000)
    return len(t)


def _reference(ad):
    tab = pq.read_table(os.path.join(ad, "telemetry", "os_nodes_stats.parquet"),
                        columns=["t", "node", "metric", "value"]).to_pylist()
    out = {}
    for r in tab:
        m = r["metric"]
        if m == "os.cpu.percent" or m.startswith("thread_pool.search."):
            out.setdefault((r["node"], m), []).append((r["t"], r["value"]))
    return out


def test_telemetry_keeps_the_same_node_series(tmp_path):
    ad = str(tmp_path)
    _write(ad, 50)
    assert saturation.Telemetry(ad).osn == _reference(ad)


def test_telemetry_does_not_build_python_rows_for_unused_metrics(tmp_path):
    ad = str(tmp_path)
    rows = _write(ad, 1500)                          # 306k rows, 4.4% of them used
    tracemalloc.start()
    try:
        tel = saturation.Telemetry(ad)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    kept = sum(len(v) for v in tel.osn.values())
    assert kept == 1500 * len(NODES) * len(USED)
    # every Python row of the whole file costs well over 300 bytes: the old full load peaks above 100 MB here
    assert peak < 0.25 * rows * 300, "peak %.1f MB for %d rows" % (peak / 2**20, rows)


def test_a_damaged_file_is_no_evidence(tmp_path):
    ad = str(tmp_path)
    os.makedirs(os.path.join(ad, "telemetry"))
    with open(os.path.join(ad, "telemetry", "os_nodes_stats.parquet"), "wb") as f:
        f.write(b"not parquet")
    assert saturation.Telemetry(ad).osn == {}
