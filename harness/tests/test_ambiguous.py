# SPDX-License-Identifier: Apache-2.0
"""D-69: an ambiguous bulk / insert is resolved by checking, never re-sent blindly; engine follow-ups (dscopy relay,
tune after a halted rehearsal, restart without a run)."""
import json
import re

import pytest

from obench.campaign import engine as eng_mod
from obench.loaders import ch_insert, os_bulk

from test_campaign import eng  # noqa: F401  (fixture)


def _pairs(lo, hi):
    out = []
    for i in range(lo, hi + 1):
        out += [b'{"index":{}}\n', json.dumps({"row_id": i, "body": "x"}).encode() + b"\n"]
    return out


class FakeOs:
    """Index of row_ids. `plan` gives the outcome of successive bulk POSTs: ok, apply_502 (applied, 502 returned),
    drop_502 (not applied), half_502 (first half applied)."""
    def __init__(self, plan=()):
        self.ids, self.plan, self.bulks = [], list(plan), 0

    def json(self, method, path, body=None, **k):
        if path.endswith("/_refresh"):
            return 200, {}
        if path == "/_plugins/_ppl":
            lo, hi = map(int, re.findall(r"row_id >= (\d+) and row_id <= (\d+)", body["query"])[0])
            return 200, {"schema": [{"name": "row_id"}], "datarows": [[x] for x in self.ids if lo <= x <= hi]}
        if "_bulk" in path:
            self.bulks += 1
            lines = body.rstrip(b"\n").split(b"\n")
            ids = [json.loads(lines[i])["row_id"] for i in range(1, len(lines), 2)]
            mode = self.plan.pop(0) if self.plan else "ok"
            if mode in ("ok", "apply_502"):
                self.ids += ids
            elif mode == "half_502":
                self.ids += ids[: len(ids) // 2]
            return (200, {"errors": False}) if mode == "ok" else (502, {"_text": "Bad Gateway"})
        raise AssertionError(path)


FAST = {"settle_s": 0.0, "poll_s": 0.0, "max_s": 5.0}


@pytest.mark.parametrize("mode,outcome,resent", [("apply_502", "applied", 0), ("drop_502", "not applied", 10),
                                                 ("half_502", "partly applied", 5)])
def test_resolve_ambiguous_outcomes(mode, outcome, resent):
    o = FakeOs([mode])
    pairs = _pairs(100, 109)
    o.json("POST", "/ix/_bulk", b"".join(pairs))
    missing, rec = os_bulk.resolve_ambiguous(o, "ix", pairs, sleep=lambda s: None, **FAST)
    assert rec["outcome"] == outcome and rec["resent"] == resent and len(missing) == 2 * resent
    assert rec["rows"] == [100, 109] and rec["duplicates"] == 0


def test_resolve_ambiguous_duplicates_fail_fast():
    o = FakeOs()
    o.ids = list(range(100, 110)) + [103]
    with pytest.raises(os_bulk.AmbiguousBulkError, match="indexed twice"):
        os_bulk.resolve_ambiguous(o, "ix", _pairs(100, 109), sleep=lambda s: None, **FAST)


def _run_file(monkeypatch, tmp_path, plan):
    srv = FakeOs(plan)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk, "RESOLVE", FAST)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, 9)), 10), (b"".join(_pairs(10, 19)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    return srv, os_bulk._bulk_file(job)


def test_bulk_file_never_duplicates_on_502(monkeypatch, tmp_path):
    srv, st = _run_file(monkeypatch, tmp_path, ["apply_502", "drop_502"])
    assert sorted(srv.ids) == list(range(20))          # each document exactly once
    assert [a["outcome"] for a in st["ambiguous"]] == ["applied", "not applied"]
    assert st["other_retries"] == 2 and st["docs"] == 20


def test_bulk_file_partial_then_resend_and_abort_file(monkeypatch, tmp_path):
    srv, st = _run_file(monkeypatch, tmp_path, ["half_502"])
    assert sorted(srv.ids) == list(range(20)) and st["ambiguous"][0]["resent"] == 5
    (tmp_path / "ABORT").write_text("x")
    with pytest.raises(os_bulk.AmbiguousBulkError, match="aborted"):
        _run_file(monkeypatch, tmp_path, [])


# ------------------------------------------------------------------ ClickHouse
def _parquet(tmp_path, lo, hi):
    import pyarrow as pa
    import pyarrow.parquet as pq
    p = tmp_path / "part.parquet"
    pq.write_table(pa.table({"row_id": pa.array(range(lo, hi + 1), pa.uint64())}), str(p), row_group_size=4)
    return str(p)


class FakeCh:
    def __init__(self, n, uniq):
        self.n, self.uniq, self.q = n, uniq, []

    def query(self, sql, timeout_s=600, **k):
        self.q.append(sql)
        return {"rows": [[self.n, self.uniq]]}


@pytest.mark.parametrize("n,uniq,outcome", [(0, 0, "not applied"), (10, 10, "applied")])
def test_resolve_insert(tmp_path, n, uniq, outcome):
    f = _parquet(tmp_path, 50, 59)
    assert ch_insert.file_row_range(f) == (50, 59)
    h = FakeCh(n, uniq)
    r = ch_insert.resolve_insert(h, "db", "logs", f, 10, settle_s=0, poll_s=0, sleep=lambda s: None)
    assert r["outcome"] == outcome and "RowId >= 50 AND RowId <= 59" in h.q[0] and "db.otel_logs " in h.q[0]


@pytest.mark.parametrize("n,uniq", [(5, 5), (20, 10)])
def test_resolve_insert_partial_or_duplicate_fails(tmp_path, n, uniq):
    f = _parquet(tmp_path, 50, 59)
    with pytest.raises(ch_insert.AmbiguousInsertError):
        ch_insert.resolve_insert(FakeCh(n, uniq), "db", "spans", f, 10, settle_s=0, poll_s=0, sleep=lambda s: None)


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


# ------------------------------------------------------------------ engine follow-ups
def test_halted_rehearsal_lets_tune_start_and_tune_waits_for_signal(eng):  # noqa: F811
    eng.bind["run_signals"] = {"tune": "tune-go"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    r = eng.spec.job("rehearsal")
    halt = {"state": "halted", "halted": {"reason": "2 failed units", "step": "r1-TC-STO-01"}, "steps": []}
    eng.remote = {"state.json": json.dumps(halt)}
    eng.step(r)
    assert eng.state["jobs"]["rehearsal"]["phase"] == "halted"
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    eng.remote = {"prep.done": "PREP=ok code abc", "tune-preflight.json": "{}"}
    eng.step(t)
    assert js["phase"] == "preparing" and js["started_after"]["rehearsal"]["phase"] == "halted"
    eng.step(t)
    eng.step(t)
    assert js["phase"] == "trials" and not js.get("current_trial") and "tune-go" in js["note"]
    eng.state["signals"]["tune-go-later"] = eng_mod.iso()     # another name: still waiting
    eng.step(t)
    assert not js.get("current_trial")
    eng.state["signals"]["tune-go@gate"] = eng_mod.iso()       # `<name>@<tag>` counts like the exact name
    eng.step(t)
    assert js["current_trial"]["slot"] == 0


def test_restart_of_a_job_that_never_ran_a_conductor(eng):  # noqa: F811
    j = eng.spec.job("t0-r3")
    js = eng.state["jobs"]["t0-r3"]
    eng.cap = {"a": 0, "b": 200}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.step(j)
    js["retries"] = 1
    eng.set_phase("t0-r3", "halted", "second infrastructure failure: sample copy")
    eng.state["signals"]["restart-t0-r3@x"] = eng_mod.iso()
    eng.step(j)
    assert js["retries"] == 0 and js["restarts_without_run"][0]["signal"] == "restart-t0-r3@x"
    assert js["phase"] in ("checking", "preparing") and not js.get("aborted")


# ------------------------------------------------------------------ D-70: load path per tier
def test_load_path_prebuilt_for_m_parquet_fallback_for_s():
    from obench.loaders import multi
    ls = {"os_procs": 144, "bulk_mb": 10, "prebuilt": True, "ch_procs": 12,
          "os_parquet": {"os_procs": 96, "bulk_mb": 10, "from": "sweep"}}
    env = {"loader": ls, "datasets_prebuilt": {"M": {"bucket": "d", "prefix": "datasets/M/42/os-bulk"}}}
    m = multi.load_path(env, {"tier": "M", "root": "/data/M/"}, "os")
    assert m["path"] == "prebuilt" and m["conc"] == 144 and m["prebuilt"]["root"] == "/data/M"
    s = multi.load_path(env, {"tier": "S", "root": "/data/S"}, "os")
    assert s["path"] == "parquet" and s["conc"] == 96 and s["prebuilt"] is None and s["fallback_from"] == "sweep"
    assert multi.load_path(env, {"tier": "S", "root": "/data/S"}, "ch")["conc"] == 12
    no_fb = dict(env, loader={k: v for k, v in ls.items() if k != "os_parquet"})
    with pytest.raises(RuntimeError, match="no pre-built bulk set"):
        multi.load_path(no_fb, {"tier": "S", "root": "/data/S"}, "os")


def test_sweep_steps_choose_the_load_path_like_the_scored_load(tmp_path, monkeypatch):
    """D-70 in the loader sweep: the tier's pre-built set when it has one, else the Parquet path when the loader
    setting names one (os_parquet), else an error."""
    from obench import sweep
    from obench.loaders import multi
    seen = []

    def fake_run(env, system, files, conc, out_dir, **k):
        seen.append(k["prebuilt"])
        return {"rc": {"local": 0}, "workers": [], "clients": ["local"]}
    monkeypatch.setattr(multi, "run", fake_run)
    monkeypatch.setattr(multi, "summarize", lambda *a: {"errors": 0, "client_cpu_max_avg_pct": 10.0,
                                                        "rows_per_s": 5.0, "throttled_429": 0})
    for name in ("_drop", "_ensure", "sampler", "engine_summary"):
        monkeypatch.setattr(sweep, name, lambda *a: {})
    monkeypatch.setattr(sweep.time, "sleep", lambda s: None)
    ls = {"prebuilt": True, "os_parquet": {"os_procs": 96, "bulk_mb": 10, "from": "sweep"}}
    env = {"run_id": "r", "loader": ls, "datasets_prebuilt": {"M": {"bucket": "d", "prefix": "datasets/M/os-bulk"}},
           "datasets": {t: {"manifest_doc": {"files": []}, "root": "/data/%s/" % t} for t in ("M", "S")}}
    kw = {"ramp_s": 0, "steady_s": 0, "settle_s": 0, "log": lambda m: 0}
    m = sweep.run_step(env, "os", 8, 10, str(tmp_path), tier="M", **kw)
    assert m["prebuilt"] and m["step"].endswith("-pb") and seen[-1]["root"] == "/data/M"
    s = sweep.run_step(env, "os", 8, 10, str(tmp_path), tier="S", **kw)
    assert s["prebuilt"] is False and seen[-1] is None and s["prebuilt_fallback"].startswith("no pre-built set")
    no_fb = dict(env, loader={"prebuilt": True})
    with pytest.raises(RuntimeError, match="no pre-built bulk set"):
        sweep.run_step(no_fb, "os", 16, 10, str(tmp_path), tier="S", **kw)


def test_sweep_result_follows_the_path_its_steps_took_and_a_resume_needs_no_manifest(tmp_path, monkeypatch):
    """A sweep with loader.prebuilt on a tier without a pre-built set ran its steps on the Parquet path: its result
    says so (prebuilt false, the fallback note) under the file name the engine reads. A resumed sweep finds its
    finished steps without the dataset manifest."""
    import json
    from obench import sweep
    from obench.loaders import multi
    monkeypatch.setattr(multi, "run", lambda *a, **k: {"rc": {"local": 0}, "workers": [], "clients": ["local"]})
    monkeypatch.setattr(multi, "summarize", lambda *a: {
        "errors": 0, "client_cpu_max_avg_pct": 10.0, "rows_per_s": 5.0, "throttled_429": 0, "mb_per_s": 1.0,
        "latency_s": {"p50": 1.0, "p99": 2.0}})
    for name in ("_drop", "_ensure", "sampler", "engine_summary"):
        monkeypatch.setattr(sweep, name, lambda *a: {})
    monkeypatch.setattr(sweep.time, "sleep", lambda s: None)
    ls = {"prebuilt": True, "os_parquet": {"os_procs": 96, "bulk_mb": 10, "from": "sweep"}}
    env = {"run_id": "r", "loader": ls, "datasets": {"S": {"manifest_doc": {"files": []}, "root": "/data/S/"}}}
    kw = {"ramp_s": 0, "steady_s": 0, "settle_s": 0, "log": lambda m: 0}
    out = sweep.sweep(env, "os", [4], str(tmp_path), tier="S", max_extend=0, bulk_step=False, **kw)
    assert out["prebuilt"] is False and out["prebuilt_fallback"].startswith("no pre-built set for tier S")
    assert json.loads((tmp_path / "sweep-os-pb.json").read_text())["prebuilt"] is False
    gone = dict(env, datasets={"S": {"manifest": str(tmp_path / "no-such-manifest.json"), "root": "/data/S/"}})
    assert sweep.run_step(gone, "os", 4, 10, str(tmp_path), tier="S", **kw)["step"] == "os-c4-b10"


def test_sweep_5mb_setting_keeps_prebuilt(tmp_path, monkeypatch):
    from obench import sweep

    def step(env, system, conc, bulk_mb, out_dir, *a, **k):
        return {"step": "os-c%d-b%g-pb" % (conc, bulk_mb), "conc": conc, "bulk_mb": bulk_mb, "rule_ok": True,
                "prebuilt": True, "summary": {"rows_per_s": float(conc * (2 if bulk_mb == 5 else 1)), "mb_per_s": 1.0,
                                              "errors": 0, "throttled_429": 0, "client_cpu_max_avg_pct": 10.0,
                                              "latency_s": {"p50": 1.0, "p99": 2.0}}}
    monkeypatch.setattr(sweep, "run_step", step)
    out = sweep.sweep({"loader": {"prebuilt": True}}, "os", [4, 8], str(tmp_path), log=lambda m: 0)
    assert out["setting"]["bulk_mb"] == 5 and out["setting"]["prebuilt"] is True


def test_engine_writes_parquet_fallback_setting(eng):  # noqa: F811
    from test_campaign import _to_running
    _to_running(eng, "t0-r1")
    upd = [x for x in eng.ssh_log if "env-run.json" in x and "loader" in x][-1]
    assert '"os_procs": 144' in upd and '"os_parquet": {"os_procs": 96, "bulk_mb": 10.0, "from": "sweep"}' in upd
    ld = eng.loader_env(eng.spec.job("t0-r1"), {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}})
    assert "os_parquet" not in ld and ld["os_procs"] == 96
