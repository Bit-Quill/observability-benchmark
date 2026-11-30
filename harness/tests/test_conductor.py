# SPDX-License-Identifier: Apache-2.0
"""Conductor: plans and dry runs, the W2 cache precondition, the archive check and the campaign report groups."""
import json
import os
import types
from pathlib import Path

from obench import caches, catalog, cli, conductor
from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.rundir import RunDir, read_json


# ------------------------------------------------------------------ the cache precondition
def _rec(off=(("index.queries.cache.enabled", "index.requests.cache.enable")), qs=None, session_qc="0"):
    e = _env(False)
    e["workload"] = "w2"
    ix = caches.os_indices(e)[0][0]
    ch = caches.ch_capture({}, FakeCh())
    ch["settings"]["use_query_cache"]["value"] = session_qc
    return ix, {"os_policy": "off", "os": caches.os_capture(e, CacheOs(off={(ix, k) for k in off})),
                "ch_query_settings": {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}
                if qs is None else qs, "ch": ch}


class _Run:
    def __init__(self, d):
        self.d, self.events = d, []

    def p(self, n):
        return str(self.d / n)

    def event(self, *a, **k):
        self.events.append((a, k))


def _self(tmp_path, workload):
    s = types.SimpleNamespace(env={"workload": workload} if workload else {}, run=_Run(tmp_path),
                              _caches_at={"r1-TC-STO-01"})
    s.lane_env = lambda system, rnd: {}
    return s


def test_the_conductor_halts_a_w2_round_and_leaves_w1_alone(tmp_path, monkeypatch):
    ix, bad = _rec(off=["index.queries.cache.enabled"])
    monkeypatch.setattr(caches, "capture", lambda a, b: json.loads(json.dumps(bad)))
    step = types.SimpleNamespace(key="r1-TC-STO-01", round=1)
    w1 = _self(tmp_path, None)
    assert conductor.Conductor.caches_before(w1, step) is None                  # a W1 round: recorded, no check
    assert "w2_refused" not in json.loads((tmp_path / caches.FILE).read_text())
    s = _self(tmp_path, "w2")
    why = conductor.Conductor.caches_before(s, step)
    assert why.startswith("D-365: ") and "%s index.requests.cache.enable=true (engine default)" % ix in why
    assert json.loads((tmp_path / caches.FILE).read_text())["w2_refused"]
    assert conductor.Conductor.caches_steps(types.SimpleNamespace(env={}, run=s.run), []) == set()   # read again
    _, good = _rec()
    monkeypatch.setattr(caches, "capture", lambda a, b: json.loads(json.dumps(good)))
    assert conductor.Conductor.caches_before(_self(tmp_path, "w2"), step) is None
    assert conductor.Conductor.caches_steps(types.SimpleNamespace(env={}, run=s.run), []) is None    # read once


KEYS = caches.OS_KEYS


class CacheOs:
    def __init__(self, off=()):
        self.off = set(off)

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        if path.startswith("/_alias/"):
            return 200, {"obench-logs-d1-2026.01.01": {"aliases": {"obench-logs-d1": {}}},
                         "obench-logs-d1-write": {"aliases": {"obench-logs-d1": {"is_write_index": True}}}}
        ix = path.strip("/").split("/")[0]
        st = {k: "false" for k in KEYS if (ix, k) in self.off}
        return 200, {ix: {"settings": st, "defaults": {k: "true" for k in KEYS if k not in st}}}


class FakeCh:
    hosts = ["n1"]

    def query(self, q, host=None, timeout_s=None):
        if "system.server_settings" in q:
            return {"rows": [["mark_cache_size", "5368709120", 0], ["uncompressed_cache_size", "8589934592", 1]]}
        return {"rows": [["use_query_cache", "0", 0], ["use_query_condition_cache", "1", 0],
                         ["use_uncompressed_cache", "0", 0]]}


def _env(daily=True):
    e = dict(ENV) if daily else {"os_attr_layout": "typed"}
    e["round_targets"] = {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                "clickhouse_database": "obench_r1"}}
    e["round"] = 1
    return e


ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-np2-w2.yaml"
JOBS = {"p1-np2-w2-xs": ("WX", "XS", 0.5), "p1-np2-w2-s": ("WS", "S", 1.5), "p1-np2-w2-m": ("WM", "M", 6.5)}


def test_every_job_is_its_own_report_group():
    s = load_spec(str(SPEC))

    class Eng:
        spec = s
    gs = campreport.groups(Eng())
    assert sorted(gs) == sorted(t for _, t, _ in JOBS.values())
    for g in gs:
        assert [j.id for j in campreport.report_jobs(Eng(), g)] == [k for k, v in JOBS.items() if v[1] == g]


ROOT_C1_PLAN = catalog.REPO_ROOT
PLANS = os.path.join(ROOT_C1_PLAN, "plans")


def test_cli_dry_run_and_plan(capsys, tmp_path):
    assert cli.main(["run", "--plan", os.path.join(PLANS, "smoke-S.yaml"), "--env", "fake", "--dry-run",
                     "--out", str(tmp_path)]) == 0
    assert cli.main(["plan", os.path.join(PLANS, "smoke-S.yaml"), "--only", "TC-SER-01", "--query", "Q12"]) == 0
    assert "r1-TC-SER-01-os" in capsys.readouterr().out


def test_archive_check_reads_only_changed_files(tmp_path, monkeypatch):
    """ARCHIVE-CHECK.json lists every file with its SHA-256; a file whose size and mtime did not change since the
    last check is not read again (a round's run folder holds tens of GB)."""
    import hashlib
    from types import SimpleNamespace
    from obench import archive
    rd = RunDir(str(tmp_path), "a")
    os.makedirs(rd.p("u", "a1"))
    for rel, body in (("run.json", "{}"), ("u/a1/result.json", "1"), ("u/a1/requests.parquet", "x" * 100)):
        open(rd.p(rel), "w").write(body)
    c = conductor.Conductor(SimpleNamespace(doc={}), None, {"archive": {"command": "true {run_dir}"}}, rd, None)
    calls, real = [], archive._sha
    monkeypatch.setattr(archive, "_sha", lambda p: (calls.append(os.path.relpath(p, rd.path)), real(p))[1])
    st = {"archive": {}}
    c.archive(st, "s1")
    assert sorted(calls) == ["run.json", "u/a1/requests.parquet", "u/a1/result.json"]
    open(rd.p("u", "a1", "result.json"), "w").write("22")
    c.archive(st, "s2")
    assert calls[3:] == ["u/a1/result.json"]
    chk = read_json(rd.p("ARCHIVE-CHECK.json"))
    assert chk["ok"] and chk["step"] == "s2" and st["archive"]["s2"]["files"] == 3
    assert {f["path"]: (f["bytes"], f["sha256"]) for f in chk["files"]} == {
        rel: (os.path.getsize(rd.p(rel)), hashlib.sha256(open(rd.p(rel), "rb").read()).hexdigest())
        for rel in ("run.json", "u/a1/result.json", "u/a1/requests.parquet")}
