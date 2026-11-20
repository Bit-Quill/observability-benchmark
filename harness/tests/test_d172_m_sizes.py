# SPDX-License-Identifier: Apache-2.0
"""D-172: tier M sizes. (1) The pre-load layout check and the row check's expected values read a file in batches of at
most 1M rows and never join a whole file's column (a tier M map column passes Arrow's 32-bit offset limit); their
results on XS- and S-shaped files equal those of the code before D-172 (REFERENCE), whatever the batch size. (2) A
ClickHouse load sends a file of more than SLICE_ROWS rows as slices of at most SLICE_ROWS rows, one insert each, and
every XS or S file whole as before; a failed slice is an unresolved insert that stops the client. (3) A failed
concurrent load names the failed file and its reason before any cut. (4) A job's "waiting for ..." note ends with the
phase it was written in."""
import io
import json

import pytest

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")


# ------------------------------------------------------------------ deterministic XS/S-shaped files
def _maps(rng, n, pool, k):
    keys, vals, offs = [], [], [0]
    for _ in range(n):
        m = int(rng.integers(0, k + 1))
        ks = list(rng.choice(pool, size=m, replace=False)) if m else []
        keys += ks
        vals += ["v%d" % int(rng.integers(0, 50)) for _ in ks]
        offs.append(len(keys))
    return pa.MapArray.from_arrays(pa.array(offs, pa.int32()), pa.array(keys, pa.string()), pa.array(vals, pa.string()))


def build(tmp, signal, n_files, rows, row_group, seed=7):
    """n_files Parquet files of one signal, `rows` rows each, in row groups of `row_group` rows (several chunks)."""
    import numpy as np
    rng = np.random.default_rng(seed + (0 if signal == "logs" else 1000))
    pool = ["http.method", "http", "http.route", "net.peer", "net.peer.name", "user.id", "a", "a.b", "a.b.c", "k%d"]
    pool = [p if p != "k%d" else "k" for p in pool] + ["k%d" % i for i in range(12)]
    out = []
    for i in range(n_files):
        ts = (1_700_000_000_000_000_000 + (i * rows + np.arange(rows)) * 37_000_000_000).astype("int64")
        hi = rng.integers(1, 2**62, size=rows) % (rows // 3)        # repeated trace ids: several rows per trace
        tid = ["%016x%016x" % (int(x) * 2654435761, int(x)) if x % 7 else "" for x in hi]
        if signal == "spans":
            tid = [t or "%016x%016x" % (j + 1, j) for j, t in enumerate(tid)]
        cols = {"timestamp": pa.array(ts, pa.timestamp("ns")), "trace_id": pa.array(tid, pa.string()),
                "service_name": pa.array(["svc%d" % int(x) for x in rng.integers(0, 5, size=rows)], pa.string()),
                "resource_attributes": _maps(rng, rows, pool, 3)}
        if signal == "logs":
            cols["severity_number"] = pa.array(rng.integers(1, 24, size=rows).astype("int32"))
            cols["body"] = pa.array([("logtype=ws:access x %d" if x % 3 == 0 else "line %d") % x
                                     for x in rng.integers(0, 10**6, size=rows)], pa.string())
            cols["log_attributes"] = _maps(rng, rows, pool, 4)
        else:
            cols["status_code"] = pa.array(["STATUS_CODE_%s" % ("ERROR" if x == 0 else "OK")
                                            for x in rng.integers(0, 9, size=rows)], pa.string())
            cols["duration_ns"] = pa.array(rng.integers(1, 10**9, size=rows).astype("int64"))
            cols["span_attributes"] = _maps(rng, rows, pool, 4)
            ev_attr = _maps(rng, rows, pool, 2)
            st = pa.StructArray.from_arrays([pa.array(["e"] * rows), ev_attr], names=["name", "attributes"])
            offs = pa.array(list(range(0, rows + 1)), pa.int32())
            cols["events"] = pa.ListArray.from_arrays(offs, st)
        p = tmp / ("%s-part-%06d.parquet" % (signal, i))
        pq.write_table(pa.table(cols), str(p), row_group_size=row_group)
        out.append(str(p))
    return out


SHAPES = {"XS": (2, 3000, 1000), "S": (3, 2500, 700)}


def outputs(tmp):
    """{shape: {signal: {layout, rows}}} of the scans; also used to produce REFERENCE from the code before D-172."""
    from obench import rowcheck
    from obench.loaders import layoutcheck
    res = {}
    for shape, (n, rows, rg) in SHAPES.items():
        d = tmp / shape
        d.mkdir(exist_ok=True)
        res[shape] = {}
        for sig in ("logs", "spans"):
            fs = build(d, sig, n, rows, rg)
            res[shape][sig] = {"layout": layoutcheck.scan_files(fs, sig),
                               "rows": rowcheck.expected_signal(fs, sig, tmp=str(d))}
    return json.loads(json.dumps(res, sort_keys=True, default=str))




def _ref():
    import pathlib
    return json.loads((pathlib.Path(__file__).parent / "data" / "d172-reference.json").read_text())


@pytest.mark.parametrize("batch", [None, 1000, 333])
def test_scans_equal_the_code_before_d172_at_any_batch_size(tmp_path, monkeypatch, batch):
    from obench import rowcheck
    from obench.loaders import layoutcheck
    if batch:                       # smaller batches than a file stand for a tier M file read in 1M-row batches
        monkeypatch.setattr(layoutcheck, "BATCH_ROWS", batch)
        monkeypatch.setattr(rowcheck, "BATCH_ROWS", batch)
    assert outputs(tmp_path) == _ref()


def test_keys_and_rows_offsets_rows_per_chunk():
    import numpy as np

    from obench.loaders import layoutcheck
    rng = np.random.default_rng(1)
    a, b = _maps(rng, 5, ["x", "y", "z"], 3), _maps(rng, 4, ["x", "y", "z"], 3)
    k1, r1 = layoutcheck.keys_and_rows(pa.chunked_array([a, b]))
    k2, r2 = layoutcheck.keys_and_rows(pa.concat_arrays([a, b]))
    assert k1.tolist() == k2.tolist() and r1.tolist() == r2.tolist()
    k3, r3 = layoutcheck.keys_and_rows(pa.chunked_array([], type=a.type))
    assert len(k3) == len(r3) == 0


def test_no_whole_file_column_join_in_the_scans():
    import inspect

    from obench import rowcheck
    from obench.loaders import layoutcheck
    assert "combine_chunks" not in inspect.getsource(layoutcheck)
    assert "read_table" not in inspect.getsource(layoutcheck)
    assert "read_table" not in inspect.getsource(rowcheck.expected_signal)


# ------------------------------------------------------------------ ClickHouse inserts
class _H:
    hosts = ["h1", "h2", "h3"]

    def __init__(self, fail_at=None):
        self.posts, self.fail_at = [], fail_at

    def __call__(self, env):
        return self

    def size_pool(self, n):
        pass

    def post(self, sql, params=None, host=None, data=None, timeout_s=None):
        body = data.read() if hasattr(data, "read") else data
        self.posts.append({"sql": sql, "host": host, "body": body, "file_handle": hasattr(data, "read")})
        if self.fail_at is not None and len(self.posts) - 1 == self.fail_at:
            return 500, b"Code: 241. DB::Exception: (total) memory limit exceeded", {}, 0, 0, None
        n = pq.read_table(io.BytesIO(body)).num_rows
        return 200, b"", {"X-ClickHouse-Summary": json.dumps({"written_rows": str(n)})}, 0, 0, None


def _files(tmp, rows_each):
    fs = []
    for i, n in enumerate(rows_each):
        p = tmp / ("part-%06d.parquet" % i)
        pq.write_table(pa.table({"timestamp": pa.array(range(n), pa.int64()), "body": ["b"] * n}), str(p),
                       row_group_size=max(1, min(n, 100_000)), compression="zstd")
        fs.append(("logs", str(p), n))
    return fs


def _run(monkeypatch, tmp, files, srv, conc=1):
    import obench.backends.chhttp as chhttp
    from obench.loaders import multi
    monkeypatch.setattr(chhttp, "ChHttp", srv)
    out = tmp / "o"
    out.mkdir(exist_ok=True)
    res = multi._ch_worker({"ch": {}}, files, conc, str(out), None, 0, "cs")
    recs = [json.loads(x) for x in (out / "inserts.jsonl").read_text().splitlines()]
    return res, recs


def test_xs_and_s_files_are_sent_whole_as_before(monkeypatch, tmp_path):
    from obench.loaders import multi
    assert multi.SLICE_ROWS == 1_000_000
    files = _files(tmp_path, [1_000_000, 6642, 116080])        # the largest XS/S file size and two small ones
    srv = _H()
    res, recs = _run(monkeypatch, tmp_path, files, srv)
    assert len(srv.posts) == 3 and all(p["file_handle"] for p in srv.posts)
    for (t, f, n), p in zip(files, srv.posts):
        assert p["body"] == open(f, "rb").read()                 # the file's own bytes, one insert per file
    assert [r["rows"] for r in recs] == [1_000_000, 6642, 116080] and not any("slice" in r for r in recs)
    assert [r["host"] for r in recs] == ["h1", "h2", "h3"]


def test_an_m_file_is_sent_in_slices_of_at_most_slice_rows(monkeypatch, tmp_path):
    from obench.loaders import multi
    monkeypatch.setattr(multi, "SLICE_ROWS", 1000)
    files = _files(tmp_path, [2500, 1000])
    srv = _H()
    res, recs = _run(monkeypatch, tmp_path, files, srv)
    sizes = [pq.read_table(io.BytesIO(p["body"])).num_rows for p in srv.posts]
    assert sizes == [1000, 1000, 500, 1000]
    assert not srv.posts[0]["file_handle"] and srv.posts[3]["file_handle"]     # the 1000-row file is sent whole
    got = pa.concat_tables([pq.read_table(io.BytesIO(p["body"])) for p in srv.posts[:3]])
    assert got.equals(pq.read_table(files[0][1]))                # every row once, in file order, same types
    sl = [r for r in recs if r.get("file") == "part-000000.parquet"]
    assert [(r["slice"], r["row_from"], r["rows"], r["status"]) for r in sl] == [
        (0, 0, 1000, 200), (1, 1000, 1000, 200), (2, 2000, 500, 200)]
    f0 = next(r for r in res if r["file"] == "part-000000.parquet")
    assert f0["status"] == 200 and f0["slices"] == 3 and f0["rows"] == f0["rows_sent"] == 2500 and "error" not in f0
    assert sum(r["rows"] for r in recs if r["status"] == 200 and not r.get("error")) == 3500


def test_a_failed_slice_is_unresolved_and_stops_the_client(monkeypatch, tmp_path):
    from obench.drivers import ingest
    from obench.loaders import multi
    monkeypatch.setattr(multi, "SLICE_ROWS", 1000)
    files = _files(tmp_path, [2500, 2500])
    srv = _H(fail_at=1)
    res, recs = _run(monkeypatch, tmp_path, files, srv)
    assert len(srv.posts) == 2                                   # nothing after the failed slice
    assert [(r["slice"], r["status"], bool(r.get("error"))) for r in recs] == [(0, 200, False), (1, 500, True)]
    assert recs[1]["ambiguous"][0]["outcome"] == "unresolved"
    f0, f1 = res
    assert f0["error"].startswith("Code: 241") and f0["status"] == 500 and f0["ambiguous"][0]["slice"] == 1
    assert f0["rows_sent"] == 1000 and "aborted" in f1["error"]
    # the request records count only the acknowledged slice; the failed one is not counted
    assert sum(r["rows"] for r in recs if r.get("status") == 200 and not r.get("error")) == 1000
    text = ingest.load_failure_text([{"system": "cs", "files": 2, "per_file": res, "failed": 2}])
    assert "1 failed, 1 not sent after a failure" in text
    assert "logs part-000000.parquet slice 1 on h1: status 500: Code: 241" in text


# ------------------------------------------------------------------ load failure text, job note
def test_the_load_failure_names_the_failed_file_before_the_cut():
    from obench.drivers import ingest
    ok = [{"target": "spans", "file": "part-%06d.parquet" % i, "status": 200, "rows": 10, "host": "n1.x"}
          for i in range(40)]
    bad = {"target": "spans", "file": "part-000041.parquet", "status": 500, "host": "n2.example",
           "error": "Code: 241. DB::Exception: (total) memory limit exceeded"}
    ab = [{"target": "spans", "file": "part-%06d.parquet" % i, "error": "load aborted: an insert of this client could "
           "not be resolved exactly"} for i in range(42, 100)]
    w = {"system": "cs", "files": 100, "per_file": ok + [bad] + ab, "failed": 59}
    old = json.dumps([w])[:800]
    assert "part-000041" not in old                              # what the cut used to hide
    text = ingest.load_failure_text([w, "cli-b"])
    assert text.startswith("cs loader, 100 files: 1 failed, 58 not sent after a failure; spans part-000041.parquet on "
                           "n2: status 500: Code: 241. DB::Exception: (total) memory limit exceeded")
    assert "client cli-b: loader exited with an error" in text and len(text) <= 4000 + len(text.split(" | records")[0])


def test_a_waiting_note_ends_with_its_phase():
    from obench.campaign.engine import Engine
    js = {"phase": "ready", "history": [], "note": "waiting for the operator signal x-go (or x-go@<tag>)"}
    fake = type("F", (), {"state": {"jobs": {"x": js}}, "log": lambda self, m: None})()
    Engine.set_phase(fake, "x", "ready")
    assert js["note"].startswith("waiting for")                 # no phase change: still waiting
    Engine.set_phase(fake, "x", "running")
    assert js["note"] == "" and js["phase"] == "running"
    js["note"] = "post-plan p stops after its running unit; then q"
    Engine.set_phase(fake, "x", "halted", "conductor ended")
    assert js["note"].startswith("post-plan")                   # other notes are kept
