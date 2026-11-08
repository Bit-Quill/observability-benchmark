# SPDX-License-Identifier: Apache-2.0
"""obgen check: identity scan in bounded batches, a worker that dies fails the check, workers capped by memory."""
import os
import time

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obgen import check as ck

MAP = pa.map_(pa.string(), pa.string())


def _logs_file(path, n, bad_row=None):
    res = [[("service.name", "frontend"), ("cloud.account.id", "000000000000")] for _ in range(n)]
    attrs = [[("k", "v%d" % i)] for i in range(n)]
    body = ["line %d" % i for i in range(n)]
    if bad_row is not None:
        res[bad_row] = [("service.name", "frontend"), ("net.peer", "10.1.2.3")]
        body[bad_row] = "peer i-0" + "2ccb6e89e147967e"
    t = pa.table({"resource_attributes": pa.array(res, MAP), "log_attributes": pa.array(attrs, MAP),
                  "body": pa.array(body)})
    pq.write_table(t, path, row_group_size=4)


def test_identity_reads_in_batches_and_finds_a_late_row(tmp_path, monkeypatch):
    p = str(tmp_path / "logs.parquet")
    _logs_file(p, 10, bad_row=9)
    sizes = []
    real = pq.ParquetFile.iter_batches

    def spy(self, *a, **kw):
        for b in real(self, *a, **kw):
            sizes.append(b.num_rows)
            yield b
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", spy)
    found = ck._identity(p, "logs", batch_rows=3)
    assert max(sizes) <= 3 and sum(sizes) == 10
    assert found["resource_attributes"] == 1 and found["body"] == 1
    clean = str(tmp_path / "clean.parquet")
    _logs_file(clean, 10)
    assert ck._identity(clean, "logs", batch_rows=3) == {}


def _square(x):
    return x * x


def _die_on_three(x):
    if x == 3:
        os._exit(9)              # like a worker killed for memory
    time.sleep(0.05)
    return x


def _slow(x):
    time.sleep(30)
    return x


def test_run_pool_results_in_order():
    assert ck.run_pool(_square, list(range(8)), 3, {}, 60) == [x * x for x in range(8)]


def test_dead_worker_fails_instead_of_hanging():
    t0 = time.time()
    with pytest.raises(ck.CheckPoolError, match="died"):
        ck.run_pool(_die_on_three, list(range(8)), 2, {}, 60)
    assert time.time() - t0 < 30


def test_no_progress_times_out():
    with pytest.raises(ck.CheckPoolError, match="no check worker finished"):
        ck.run_pool(_slow, [1, 2], 2, {}, 1)


def test_mem_cap(tmp_path):
    mi = tmp_path / "meminfo"
    mi.write_text("MemTotal: 778000000 kB\nMemAvailable: %d kB\n" % (742 * 1024 * 1024))
    assert ck.mem_cap(90, 20, str(mi)) == 33            # r8g.24xlarge: 742 GiB available
    assert ck.mem_cap(8, 20, str(mi)) == 8
    mi.write_text("MemAvailable: 1024 kB\n")
    assert ck.mem_cap(90, 20, str(mi)) == 1
    assert ck.mem_cap(5, 20, str(tmp_path / "missing")) == 5
