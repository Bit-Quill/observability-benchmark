# SPDX-License-Identifier: Apache-2.0
"""Data loads and datasets: load stops and automatic restarts, an ambiguous bulk that is never sent again, a failed
ClickHouse insert, the dataset copy relay, the sample pools of a prepare, the row counts against the manifest, the
dataset mark and scan, and the archive copy."""
import hashlib
import io
import json
import os

import pytest
from botocore.exceptions import ClientError

from obench import catalog, cli, conductor, loaderrors, prepare
from obench.backends import fake
from obench.campaign import datascan, engine as eng_mod
from obench.drivers import ingest
from obench.loaders import multi, os_bulk
from obench.rundir import read_json, write_json
from obench.select import Selection
from test_campaign import _to_running, eng  # noqa: F401  (fixtures)


def _pairs(lo, hi):
    out = []
    for i in range(lo, hi + 1):
        out += [b'{"index":{}}\n', json.dumps({"traceId": "%032x" % i, "body": "x"}).encode() + b"\n"]
    return out


class FakeOs:
    """`plan` gives the outcome of successive bulk POSTs: ok, apply_502 / apply_503 (applied, 502 / 503 returned),
    drop_502 / drop_503 (not applied)."""
    def __init__(self, plan=()):
        self.docs, self.plan, self.bulks = 0, list(plan), 0

    def json(self, method, path, body=None, **k):
        if "_bulk" in path:
            self.bulks += 1
            n = body.rstrip(b"\n").count(b"\n") // 2 + 1
            mode = self.plan.pop(0) if self.plan else "ok"
            if mode in ("ok", "apply_502", "apply_503"):
                self.docs += n
            if mode == "ok":
                return 200, {"errors": False}
            return (503, {"_text": "Service Unavailable"}) if mode.endswith("503") else (502, {"_text": "Bad Gateway"})
        raise AssertionError(path)


def _run_file(monkeypatch, tmp_path, plan):
    srv = FakeOs(plan)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, 9)), 10), (b"".join(_pairs(10, 19)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    return srv, job


def test_an_ambiguous_bulk_stops_the_load_and_is_never_resent(monkeypatch, tmp_path):
    # D-138: the target indices have no row id, so a bulk whose outcome is unknown cannot be checked; the load stops
    # (D-176: a 503 stops it at once; a 502 is sent again, test_d176_retry_rules)
    srv, job = _run_file(monkeypatch, tmp_path, ["ok", "apply_503"])
    with pytest.raises(os_bulk.AmbiguousBulkError, match="cannot be checked without a row id"):
        os_bulk._bulk_file(job)
    assert srv.bulks == 2 and srv.docs == 20                 # each body sent once, the ambiguous one not again
    assert (tmp_path / "ABORT").read_text() == "f.parquet"   # the client's other files stop too
    recs = [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]
    assert [r["code"] for r in recs] == [200, 503]


def test_a_failed_clickhouse_insert_stops_the_client(monkeypatch, tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from obench.loaders import multi
    files = []
    for i in range(3):
        p = tmp_path / ("part-%d.parquet" % i)
        pq.write_table(pa.table({"body": ["x"]}), str(p))
        files.append(("logs", str(p), 1))
    posts = []

    class _H:
        hosts = ["h1"]

        def __init__(self, env):
            pass

        def size_pool(self, n):
            pass

        def post(self, sql, params=None, host=None, data=None, timeout_s=None):
            posts.append(sql)
            return (502, b"Bad Gateway", {}, 0, 0, None) if len(posts) == 1 else (200, b"", {}, 0, 0, None)

    import obench.backends.chhttp as chhttp
    monkeypatch.setattr(chhttp, "ChHttp", _H)
    (tmp_path / "o").mkdir()
    res = multi._ch_worker({"ch": {}}, files, 1, str(tmp_path / "o"), None, 0, "cs")
    assert len(posts) == 1 and posts[0].startswith("INSERT INTO obench_")
    assert sum(1 for r in res if "aborted" in str(r.get("error", ""))) == 2


# ------------------------------------------------------------------ dscopy relay between accounts
def test_dscopy_relay(monkeypatch):
    import base64
    import hashlib

    import boto3

    from obench.campaign import dscopy
    data = {"src/x/a.parquet": b"aaa", "src/x/manifest.json": None}
    man = {"files": [{"path": "a.parquet", "sha256": hashlib.sha256(b"aaa").hexdigest()}]}
    data["src/x/manifest.json"] = json.dumps(man).encode()
    dst = {}
    calls = []

    class C:
        def __init__(self, prof):
            self.prof = prof
            self.exceptions = type("E", (), {"ClientError": boto3.exceptions.botocore.exceptions.ClientError})

        def get_object(self, Bucket, Key):
            calls.append(("get", self.prof, Bucket))
            if Key not in data:
                raise self.exceptions.ClientError({"Error": {"Code": "404"}}, "GetObject")
            return {"Body": type("B", (), {"read": lambda s, d=data[Key]: d})()}

        def put_object(self, Bucket, Key, Body, **k):
            calls.append(("put", self.prof, Bucket))
            dst[Key] = Body

        def head_object(self, Bucket, Key, **k):
            if Key not in dst:
                raise self.exceptions.ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ChecksumSHA256": base64.b64encode(hashlib.sha256(dst[Key]).digest()).decode()}

        def copy_object(self, **k):
            raise AssertionError("server-side copy across accounts")

    class S:
        def __init__(self, profile_name=None, region_name=None):
            self.p = profile_name

        def client(self, _):
            return C(self.p)
    monkeypatch.setattr(dscopy.boto3, "Session", S)
    r = dscopy.copy("s3://A/src/x/", "s3://B/dst/x/", pinned=hashlib.sha256(data["src/x/manifest.json"]).hexdigest(),
                    workers=1, profile="pb", src_profile=None)
    assert r["ok"] and "dst/x/_READY" in dst and dst["dst/x/a.parquet"] == b"aaa"
    assert all(c[1] is None for c in calls if c[0] == "get") and all(c[1] == "pb" for c in calls if c[0] == "put")


SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


T0 = 1795300165.910                     # 2026-11-21T22:29:25.910Z


REASON = "Timed out waiting for transfer of snapshot TranslogTransferSnapshot [ primary term = 1, generation = 5289 ]" \
         " to complete"


TEXT = ("OS-OPT load stopped at 22:29:26Z: 36,330 items 500 translog_upload_failed_exception / i_o_exception, "
        "unresolved (D-176); the row check did not run")


def write_case(ad: str) -> None:
    """The load records of the case: client A's 30 bulks with unresolved items (one items line per item), client B's
    accepted bulks; no load-check.json (the load raised before its row check)."""
    a = os.path.join(ad, "load", "client-cli-a")
    b = os.path.join(ad, "load", "client-cli-b")
    os.makedirs(a, exist_ok=True)
    os.makedirs(b, exist_ok=True)
    split = [(12019, "translog_upload_failed_exception", 0.0, 0.267), (24311, "i_o_exception", 0.062, 0.320)]
    bulks, items = [], []
    k = 0
    for n_tot, typ, t_from, t_to in split:
        per = [n_tot // 15 + (1 if i < n_tot % 15 else 0) for i in range(15)]
        for i, n in enumerate(per):
            t = round(T0 + t_from + (t_to - t_from) * i / 14, 3)
            k += 1
            bulks.append({"t": t, "lat": 33.0, "index": "obench-logs-r1", "docs": 7200, "bytes": 10484000, "code": 200,
                          "items_429": 0, "items_err": 0, "items_retry": 0, "items_unresolved": n,
                          "failures": {"500 %s" % typ: n}, "reason": REASON, "file": "part-%06d.parquet" % k,
                          "bulk": 900 + k})
            items += [{"t": t, "index": "obench-logs-r1", "file": "part-%06d.parquet" % k, "bulk": 900 + k, "item": j,
                       "attempt": 0, "status": 500, "type": typ, "reason": REASON, "action": "unresolved"}
                      for j in range(n)]
    with open(os.path.join(a, "bulks-101.jsonl"), "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in bulks))
    with open(os.path.join(a, "items-101.jsonl"), "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in items))
    with open(os.path.join(b, "bulks-201.jsonl"), "w") as f:
        f.write("".join(json.dumps({"t": T0 - 60 + i, "lat": 30.0, "index": "obench-spans-r1", "docs": 7000,
                                    "bytes": 10400000, "code": 200, "items_429": 0, "items_err": 0,
                                    "items_retry": 0}) + "\n" for i in range(5)))
    write_json(os.path.join(ad, "manifest.json"), {"system": "os", "type": "ingest"})


# ------------------------------------------------------------------ the conductor: no further unit, halt at once
def _stopping_load(monkeypatch, calls):
    real = ingest.load_targets

    def load_targets(ctx, tier, targets, env=None, scored=None):
        calls.append(ctx.system)
        if ctx.system != "os":
            return real(ctx, tier, targets, env, scored)
        write_case(ctx.ad)
        stop = loaderrors.load_stop(ctx.ad, "os")
        raise ingest.LoadStopped(stop, stop["text"] + " | concurrent load: a client loader failed: os loader")
    monkeypatch.setattr(ingest, "load_targets", load_targets)


def test_replay_the_step_halts_after_the_stopped_unit(tmp_path, monkeypatch):
    calls = []
    _stopping_load(monkeypatch, calls)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    runs = str(tmp_path)
    res = conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-ING-01,TC-SER-01", query="Q7"), runs,
                        run_id="ls1", report=False)
    assert calls == ["os"]                              # the step's other units never loaded
    assert res["state"] == "blocked_answers" and res["halted"]["reason"] == TEXT
    st = read_json(os.path.join(runs, "ls1", "state.json"))
    h = st["halted"]
    assert h["load_stop"]["unit"] == "r1-TC-ING-01-os" and h["load_stop"]["os_side"]
    step = next(s for s in st["steps"] if s["test"] == "TC-ING-01")
    others = [u for u in step["units"] if u != "r1-TC-ING-01-os"]
    assert others and h["not_run"] == others
    by = {r["unit"]: r for r in step["units_result"]}
    assert by["r1-TC-ING-01-os"]["status"] == "failed" and by["r1-TC-ING-01-os"]["load_stop"]["text"] == TEXT
    for u in others:
        assert by[u]["status"] == "not_run" and TEXT in by[u]["reason"]
        assert not os.path.exists(os.path.join(runs, "ls1", u))      # no attempt: not run, not failed
    assert st["failed_units"] == 1 and step["status"] == "invalid"
    assert all(s["status"] == "pending" for s in st["steps"] if s["test"] == "TC-SER-01")
    ad = os.path.join(runs, "ls1", "r1-TC-ING-01-os", "a1")
    g = {x["gate"]: x for x in read_json(os.path.join(ad, "gates.json"))}
    assert g["G-03"]["detail"] == TEXT
    att = read_json(os.path.join(runs, "ls1", "r1-TC-ING-01-os", "manifest.json"))["attempts"][-1]
    assert att["load_stop"]["text"] == TEXT and att["error"].startswith("LoadStopped: " + TEXT)
    kinds = [json.loads(x)["kind"] for x in open(os.path.join(runs, "ls1", "events.jsonl"))]
    assert kinds.count("unit_not_run") == len(others) and kinds[-1] == "halt"
    # Mission Control's unit list leaves the units not run out (they show as not started, with the halt reason)
    assert {u["unit"] for u in eng_mod.round_units_status(st, "ls1") if u["step"] == step["key"]} == \
        {"r1-TC-ING-01-os"}


# ------------------------------------------------------------------ the engine: one automatic restart
def _halted(text=TEXT, os_side=True):
    return json.dumps({"state": "blocked_answers", "failed_units": 1, "current": "r1-TC-ING-01",
                       "halted": {"reason": text, "step": "r1-TC-ING-01", "at": "2026-11-21T22:31:00Z",
                                  "load_stop": {"text": text, "os_side": os_side, "system": "os" if os_side else "cs",
                                                "unit": "r1-TC-ING-01-os"},
                                  "not_run": ["r1-TC-ING-01-cs"]},
                       "steps": [{"key": "r1-TC-ING-01", "round": 2, "status": "invalid",
                                  "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-cs"],
                                  "units_result": [{"unit": "r1-TC-ING-01-os", "status": "failed"},
                                                   {"unit": "r1-TC-ING-01-cs", "status": "not_run"}]}]})


def _stop(eng, j, st):  # noqa: F811
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j)


def test_replay_one_automatic_restart_then_a_second_stop_halts(eng):  # noqa: F811
    j = _to_running(eng, "t0-r2")
    js = eng.state["jobs"]["t0-r2"]
    _stop(eng, j, _halted())
    assert js["phase"] == "aborting" and js["restart"]["auto"] and js["restart"]["conductor_run"] == "rd-t0-r2"
    assert js["restart"]["reason"] == "automatic restart 1 of 1: " + TEXT
    ev = [e for e in eng.state["events"] if e["kind"] == "auto_restart"]
    assert len(ev) == 1 and ev[0]["level"] == "alert" and TEXT in ev[0]["text"] and "attempt 2 starts" in ev[0]["text"]
    assert not any(e["kind"] == "halted" for e in eng.state["events"])
    eng.remote = {"abort-t0-r2-1.done": "ABORT=ok archived"}
    eng.step(j)
    assert js["phase"] == "checking" and js["attempt"] == 2 and js["aborted"][0]["auto"]
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "running" and js["conductor_run"] == "rd-t0-r2-a2"
    assert js["record"]["attempt_note"] == "attempt 2 after an automatic restart: automatic restart 1 of 1: " + TEXT
    # the second stop: halted, with the reason and the recovery
    _stop(eng, j, _halted())
    assert js["phase"] == "halted" and "restart" not in js
    note = js["history"][-1]["note"]
    assert TEXT in note and "not restarted: the automatic restart was used (1 of 1" in note and "restart-t0-r2@" in note
    assert len([e for e in eng.state["events"] if e["kind"] == "auto_restart"]) == 1
    assert eng.state["events"][-1]["kind"] == "halted" and eng.state["events"][-1]["level"] == "alert"
    # an operator restart still works
    eng.state["signals"]["restart-t0-r2@x"] = eng_mod.iso()
    eng.step(j)
    assert js["phase"] == "aborting" and not js["restart"].get("auto")


BUCKET = "data-bucket"


PREFIX = "datasets/v5/XS/42"


PART = b"parquet-bytes-of-the-new-dataset"


def _manifest(n_logs=1000, n_spans=900, seed=42, tier="XS"):
    return {"seed": seed, "tier": {"name": tier}, "rows": {"logs": n_logs, "spans": n_spans},
            "files": [{"path": "logs/part-000000.parquet", "signal": "logs", "rows": n_logs, "bytes": len(PART),
                       "sha256": hashlib.sha256(PART).hexdigest()}]}


def _pools(n_logs=1000, n_spans=900, seed=42, tier="XS", tag="new"):
    return {"_meta": {"tier": tier, "seed": seed, "n_logs": n_logs, "n_spans": n_spans, "generator": "obgen"},
            "services_top": [tag], "pods_alive": {}}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []

    def download_file(self, bucket, key, path):
        self.calls.append((bucket, key))
        if bucket != BUCKET or key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        with open(path, "wb") as f:
            f.write(self.objects[key])


@pytest.fixture
def run(tmp_path, monkeypatch):
    """prepare() against a fake S3 holding the objects given; returns (result env, fake S3)."""
    import boto3
    from obench.backends import ppl

    class _Os:                     # D-270: prepare only reads GET / (it sets no cluster setting)
        def json(self, m, p, *a, **k):
            assert (m, p) == ("GET", "/")
            return 200, {}
    monkeypatch.setattr(ppl, "os_http", lambda env: _Os())
    envp = tmp_path / "env.json"
    envp.write_text(json.dumps({"run_id": "stack1", "region": "us-west-2", "data_bucket": BUCKET,
                                "os": {"count": 2}, "ch": {"count": 3}}))

    def go(objects, s3_cls=FakeS3):
        s3 = s3_cls({k: (v if isinstance(v, bytes) else json.dumps(v).encode()) for k, v in objects.items()})
        monkeypatch.setattr(boto3, "client", lambda *a, **k: s3)
        out = tmp_path / "out" / "env-run.json"
        prepare.prepare(str(envp), str(out), str(tmp_path / "data"), {"XS": PREFIX}, archive=False)
        return json.loads(out.read_text()), s3
    return go


def _objects(manifest=None, pools=None, meta_pools=None):
    o = {PREFIX + "/manifest.json": manifest or _manifest(), PREFIX + "/logs/part-000000.parquet": PART}
    if pools is not None:
        o[PREFIX + "/pools.json"] = pools
    if meta_pools is not None:
        o[PREFIX + "/meta/pools.json"] = meta_pools
    return o


def _stale(tmp_path, rel="pools.json"):
    """The data directory of tier XS after an earlier dataset: its pools file and a parquet file of other rows."""
    d = tmp_path / "data" / "XS"
    (d / rel).parent.mkdir(parents=True, exist_ok=True)
    (d / rel).write_text(json.dumps(_pools(n_logs=777, n_spans=666, tag="old")))
    (d / "logs").mkdir(parents=True, exist_ok=True)
    (d / "logs" / "part-000000.parquet").write_bytes(b"parquet-bytes-of-the-old-dataset")
    return d


def test_meta_pools_of_the_prefix_is_used_when_it_has_no_top_level_pools(run, tmp_path):
    d = _stale(tmp_path, "pools.json")
    env, _ = run(_objects(meta_pools=_pools()))
    assert env["datasets"]["XS"]["pools"] == str(d / "meta" / "pools.json")
    assert json.loads((d / "meta" / "pools.json").read_text())["services_top"] == ["new"]
    assert not (d / "pools.json").exists()


def test_multi_run_clears_records_and_pushes_to_the_other_client_with_delete(tmp_path, monkeypatch):
    import subprocess
    from obench import remote
    out = tmp_path / "load"
    stale = out / "client-cli-b" / "bulks-999.jsonl"
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"index": "obench-spans-r1", "docs": 9981445, "code": 200, "t": 1}) + "\n")
    pushes = []

    class P:
        def wait(self):
            return 0

        def poll(self):
            return 0
    monkeypatch.setattr(remote, "local_client", lambda env: "cli-a")
    monkeypatch.setattr(remote, "_rsync", lambda env, src, dst, timeout=900, delete=False: pushes.append(
        (src, dst, delete)))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: P())
    env = {"_path": "/x/env.json", "intra_key": {"file": "/k"},
           "clients": [{"name": "cli-a"}, {"name": "cli-b", "private_dns": "cli-b.example"}]}
    multi.run(env, "os", {"spans": ["/d/spans/part-000000.parquet"]}, 2, str(out), clients=["cli-a", "cli-b"])
    assert not stale.exists()
    push = [x for x in pushes if x[1].endswith("client-cli-b/") and "@" in x[1]]
    assert push and push[0][2] is True


def test_concurrent_load_fails_when_records_count_more_rows_than_the_manifest(tmp_path, monkeypatch):
    from obench.drivers import ingest
    from obench.loaders import os_bulk
    monkeypatch.setattr(os_bulk.OsLoader, "ensure_index", lambda self, env, t: None)
    monkeypatch.setattr(multi, "load_path", lambda env, ds, system, ls: {"conc": 2, "bulk_mb": 10, "prebuilt": None,
                                                                          "path": "parquet"})
    monkeypatch.setattr(multi, "run", lambda *a, **k: {"workers": [], "rc": {"cli-a": 0}, "clients": ["cli-a"]})
    recs = [{"index": "obench-spans-x", "docs": 900, "code": 200, "t": 2.0},
            {"index": "obench-spans-x", "docs": 777, "code": 200, "t": 1.0}]      # a record of an earlier load
    monkeypatch.setattr(multi, "_records", lambda out_dir, system: recs)
    env = {"targets": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x", "clickhouse_database": "obench_x"}}
    ds = {"tier": "XS", "root": "/d", "manifest": {"files": [{"path": "spans/part-000000.parquet", "signal": "spans",
                                                               "rows": 900}]}}
    with pytest.raises(RuntimeError, match="count 1677 rows, more than the 900 rows"):
        ingest._load_concurrent(env, "os", ds, ["spans"], str(tmp_path), {})


botocore = pytest.importorskip("botocore.exceptions")


class FakeS3_d277_dataset_mark:
    class exceptions:
        ClientError = botocore.ClientError

    def __init__(self, objs):
        self.objs = objs           # key -> bytes, or an int (size only)
        self.puts = []

    def _get(self, Key, op):
        if Key not in self.objs:
            raise botocore.ClientError({"Error": {"Code": "404"}}, op)
        return self.objs[Key]

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._get(Key, "GetObject"))}

    def head_object(self, Bucket, Key, **kw):
        v = self._get(Key, "HeadObject")
        return {"ContentLength": v if isinstance(v, int) else len(v)}

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append((Key, kw))
        self.objs[Key] = Body


P = "datasets/v5/M/42/os-bulk-x/"


SRC = "s3://bkt/" + P


def _set(files=(("logs/a.bulk.zst", 10), ("spans/b.bulk.zst", 20)), code="c0de", kind="os-bulk-prebuilt",
         marker=None):
    man = {"files": [{"path": p, "bytes": n} for p, n in files]}
    if kind:
        man.update(kind=kind, code=code)
    raw = json.dumps(man).encode()
    objs = {P + "manifest.json": raw}
    objs.update({P + p: n for p, n in files})
    if marker:
        objs[P + marker] = b"{}"
    return objs, hashlib.sha256(raw).hexdigest()


def test_a_complete_set_is_marked_once_with_what_was_checked():
    from obench.campaign import dsmark
    objs, sha = _set()
    s3 = FakeS3_d277_dataset_mark(objs)
    r = dsmark.mark(SRC, sha, s3, code="c0de", now="2026-11-23T22:00:00Z")
    assert r["ok"] and r["marked"] and r["files"] == 2 and r["bytes"] == 30
    (key, kw), = s3.puts
    assert key == P + "_VERIFIED" and kw == {"ServerSideEncryption": "AES256"}
    body = json.loads(s3.objs[key])
    assert body["manifest_sha256"] == sha and body["files"] == 2 and body["verified_utc"] == "2026-11-23T22:00:00Z"
    assert "pre-built code equals the tree's" in body["checked"]
    # the preflight's own check (dscopy.verify, deploy/oneclick.py) now passes
    from obench.campaign import dscopy
    v = dscopy.verify(SRC, sha, s3=s3)
    assert v["ok"] and v["markers"] == ["_VERIFIED"]
    # a second run writes nothing
    r2 = dsmark.mark(SRC, sha, s3, code="c0de")
    assert r2["ok"] and not r2["marked"] and "already marked" in r2["note"] and len(s3.puts) == 1


# ------------------------------------------------------------------ archive cache is per destination
def test_archive_to_a_second_prefix_uploads_everything(tmp_path, monkeypatch):
    import boto3

    from obench import archive
    store = {}

    class S3:
        def upload_file(self, p, b, k):
            store[k] = len(open(p, "rb").read())

        def get_paginator(self, _):
            class Pg:
                def paginate(self, Bucket, Prefix):
                    return [{"Contents": [{"Key": k, "Size": v} for k, v in store.items() if k.startswith(Prefix)]}]
            return Pg()
    monkeypatch.setattr(boto3, "client", lambda *a, **k: S3())
    rd = tmp_path / "run"
    (rd / "u").mkdir(parents=True)
    (rd / "u" / "result.json").write_text("{}")
    (rd / "run.json").write_text("{}")
    assert archive.archive(str(rd), "s3://b/runs/x/conductor/c/")["ok"]
    r = archive.archive(str(rd), "s3://b/runs/x/aborted-1/c/")
    assert r["ok"] and r["uploaded"] == 2 and "runs/x/aborted-1/c/u/result.json" in store
    assert archive.archive(str(rd), "s3://b/runs/x/aborted-1/c/")["uploaded"] == 0


KNOWN = ["123456789012"]


class _Os:
    def json(self, method, path, body=None, **k):
        if path.startswith("/_cat/indices"):
            return 200, [{"index": "obench-logs-r1"}, {"index": "obench-logs-q-s"}, {"index": ".kibana"}]
        if path.endswith("/_settings"):
            return 200, {path.split("/")[1]: {"settings": {"index": {"creation_date": "1767830400000"}}}}
        idx = path.split("/")[1]
        old = idx == "obench-logs-r1"
        if path.endswith("/_count"):
            if body:
                q = json.loads(body)
                assert q["query"]["bool"]["should"][0]["terms"]
                return 200, {"count": 7 if old else 0}
            return 200, {"count": 10}
        if path.endswith("/_search"):
            v = "123456789012" if old else datascan.PLACEHOLDER
            return 200, {"hits": {"hits": [{"_source": {"resource_attributes": {"cloud.account.id": v}}}] * 3}}
        raise AssertionError(path)


class _Ch:
    def post(self, sql, **k):
        if "system.columns" in sql:
            return 200, b"obench_r1\totel_logs\nobench_r1\totel_logs_local\nobench_q_s\totel_spans_local\n", {}, 0, 0, None
        if "obench_r1" in sql:
            return 200, b"100\t3\n", {}, 0, 0, None
        return 200, b"50\t0\n", {}, 0, 0, None


def test_scan_finds_old_targets(monkeypatch):
    import obench.backends.chhttp as chm
    import obench.backends.ppl as pplm
    monkeypatch.setattr(pplm, "os_http", lambda env: _Os())
    monkeypatch.setattr(chm, "ChHttp", lambda env: _Ch())
    r = datascan.scan({"ch": {"cluster": "obench"}}, KNOWN)
    assert r["os"]["obench-logs-r1"]["known_hits"] == 7 and r["os"]["obench-logs-r1"]["sample_bad"] == 3
    assert r["os"]["obench-logs-q-s"]["sample_bad"] == 0 and ".kibana" not in r["os"]
    assert r["ch"] == {"obench_r1.otel_logs_local": {"rows": 100, "bad": 3},
                       "obench_q_s.otel_spans_local": {"rows": 50, "bad": 0}}
    assert sorted(r["old"]) == ["obench-logs-r1", "obench_r1.otel_logs_local"] and not r["errors"]
    assert "123456789012" not in json.dumps(r)
