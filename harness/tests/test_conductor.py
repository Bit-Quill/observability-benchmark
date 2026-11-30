# SPDX-License-Identifier: Apache-2.0
"""Conductor and campaign engine: plans and dry runs, reruns and the settle watch, the W2 cache precondition,
the archive check, leased stacks that are never archived or torn down, and the campaign report groups."""
import json
import os
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest
import yaml

from obench import caches, catalog, cli, conductor
from obench.campaign import campreport, engine as eng_mod
from obench.campaign.spec import load_spec
from obench.drivers import ingest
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


def test_a_leased_stack_is_neither_archived_nor_torn_down_until_the_lease_ends(eng, tmp_path):
    """The secondary post-plan runs while the round's stack is leased (registry, D-73) to another campaign id: the
    owning engine does nothing on it, so a finished post-plan is not archived and an archived job is not torn down;
    after the lease ends the job archives and tears down as before."""
    from obench.campaign import registry
    from types import SimpleNamespace as NS
    regp = tmp_path / "reg.json"
    regp.write_text(json.dumps({"campaigns": [], "leases": []}))
    eng.bind["registry"] = str(regp)
    other = NS(bind={"registry": str(regp)}, spec=NS(name="t-d84"))
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)
    assert js["phase"] == "running" and js["post"]["run"].endswith("-tp")      # the throughput post-plan started
    registry.lease(other, js["run"], "a")                                       # its conductor exited: lease
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "running" and not js["post"].get("ended") and "leased to t-d84" in js["note"]
    registry.unlease(other, js["run"])
    eng.step(j)                                                                 # -> archiving
    assert js["phase"] == "archiving"
    registry.lease(other, js["run"], "a")                                       # leased while archiving
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "archiving" and not eng.state["stacks"].get("rc", {}).get("down")
    assert registry.unlease(other, js["run"])
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


FIXTURES = Path(__file__).resolve().parent / "fixtures"
SPEC_LIVE = FIXTURES / "campaigns" / "headline-v1.yaml"   # the engine tests' spec: every job kind


def _full_scope_spec() -> Path:
    """The fixture spec with the T0 rounds at their full scope (headline-T0 plus the post-plan): the engine tests
    exercise every phase; SPEC_LIVE itself has the reduced M-core rounds with their own post-plans."""
    import re
    import tempfile
    txt = SPEC_LIVE.read_text()
    for r, est in (("1", 20), ("2", 17), ("3", 20)):
        txt = re.sub(r"(id: t0-r%s, kind: round, stack: [CDE], )plan: plans/m-core-q.yaml(, round: %s, loader_from: "
                     r"\[sweep, sweep-pb\],)\n\s+estimate_h: 7, post_plan: plans/m-core-q-d80.yaml, teardown: false,"
                     r"\n\s+params: \{[^}]*\}\}" % (r, r),
                     r"\1plan: plans/headline-T0.yaml\2 estimate_h: %d}" % est, txt)
    assert "plan: plans/m-core-q" not in txt
    d = Path(tempfile.mkdtemp(prefix="obench-spec-")) / "campaigns"
    d.mkdir()
    (d / "headline-v1.yaml").write_text(txt)
    return d / "headline-v1.yaml"


SPEC_CAMPAIGN = _full_scope_spec()


# ------------------------------------------------------------------ engine with fakes
class FakeEngine(eng_mod.Engine):
    def __init__(self, *a, **k):
        self.cap = {"a": 300, "b": 0}
        self.remote = {}
        self.ssh_log = []
        self.sso = "OpenSearch_3_7_R20261023-P2"
        self.update = {}
        super().__init__(*a, **k)

    def capacity(self, acct_key):
        return {"quota": 512, "used": 0, "free": self.cap.get(acct_key, 0)}

    def bg(self, name, cmd, cwd=None):
        d = self.home / "bg" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "rc").write_text("0")
        if "obench.env deploy" in cmd:
            run = name.split("-")[1]
            p = self.stack_env_path(run)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(fake_env(run)))
        return {"name": name, "pid": os.getpid(), "dir": str(d), "started": eng_mod.iso(), "cmd": cmd}

    def aws(self, acct_key):
        eng = self

        def call(*args, check=True, parse=True):
            if args[:2] == ("s3api", "head-object"):
                return {"ok": True}
            if args[:2] == ("ec2", "describe-instances"):
                ids = args[3:]
                return {"Reservations": [{"Instances": [
                    {"InstanceId": i, "InstanceType": "r8g.4xlarge" if i.startswith("ich") else "c7g.8xlarge",
                     "Placement": {"AvailabilityZone": "us-west-2a"}, "State": {"Name": "running"}} for i in ids]}]}
            if args[:2] == ("ec2", "describe-availability-zones"):
                return {"AvailabilityZones": [{"ZoneName": "us-west-2a", "ZoneId": "usw2-az2"}]}
            if args[:2] == ("opensearch", "describe-domain"):
                return {"DomainStatus": {"ServiceSoftwareOptions": {"CurrentVersion": eng.sso, **eng.update},
                                         "ClusterConfig": {"InstanceType": "or2.4xlarge.search"},
                                         "VPCOptions": {"AvailabilityZones": ["us-west-2a"]}}}
            return {}
        call.must = call
        call.exists = call
        return call

    def ssh(self, env, cmd, timeout=120):
        self.ssh_log.append(cmd)
        out = ""
        for k, v in self.remote.items():
            if k in cmd:
                out = v
                break
        return subprocess.CompletedProcess([], 0, out, "")

    def scp_to(self, env, local, remote, timeout=600):
        return subprocess.CompletedProcess([], 0, "", "")

    def scp_from(self, env, remote, local, timeout=600):
        name = os.path.basename(remote)
        if name in self.remote:
            Path(local).write_text(self.remote[name])
            return subprocess.CompletedProcess([], 0, "", "")
        return subprocess.CompletedProcess([], 1, "", "missing")

    def publish(self):
        pass


def fake_env(run):
    return {"run_id": run, "created": eng_mod.iso(), "az_id": "usw2-az2",
            "prices": {"os_node": 1.602, "os_master": 0.14, "ch_node": 0.9425, "client": 1.156},
            "os": {"domain": "obench-" + run, "count": 3, "masters": {"count": 3}, "instance_type": "or2.4xlarge.search"},
            "ch": {"count": 3, "instance_type": "r8g.4xlarge", "tag": "v26.10.2.103-stable",
                   "hosts": [{"instance_id": "ich%d" % i, "instance_type": "r8g.4xlarge"} for i in range(3)]},
            "client_spec": {"instance_type": "c7g.8xlarge"},
            "clients": [{"name": "cli-a", "instance_id": "icl0", "public_ip": "198.51.100.1", "private_dns": "a",
                         "instance_type": "c7g.8xlarge"},
                        {"name": "cli-b", "instance_id": "icl1", "public_ip": "198.51.100.2", "private_dns": "b",
                         "instance_type": "c7g.8xlarge"}],
            "resources": {"instances": ["ich0", "ich1", "ich2", "icl0", "icl1"]},
            "ssh": {"user": "ubuntu", "key_file": "x"}}


@pytest.fixture
def eng(tmp_path):
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a"}, "B": {"run_id": "rb", "account": "a", "existing": True},
                    "C": {"run_id": "rc", "prefer": ["b", "a"]}, "D": {"run_id": "rd", "prefer": ["b", "a"]},
                    "E": {"run_id": "re", "prefer": ["b", "a"]}, "R": {"run_id": "rr"},
                    "T1a": {"run_id": "rt1"}, "T1b": {"run_id": "rt2"}}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    for r in ("ra", "rb"):
        p = home / "stacks" / r / "env.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(fake_env(r)))
    e = FakeEngine(str(SPEC_CAMPAIGN), str(bp), log=lambda m: None)
    e._bp = str(bp)
    return e


def _to_running(eng, jid):
    j = eng.spec.job(jid)
    eng.cap = {"a": 300, "b": 300}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 24}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    for _ in range(6):
        eng.step(j)
    assert eng.state["jobs"][jid]["phase"] == "running"
    return j


def _slow_settle_watch(env, system, ad, result):
    def go():
        time.sleep(0.5)
        json.dump({"targets": {"logs": {"settled": True}}}, open(os.path.join(ad, "settle.json"), "w"))
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def test_rerun_waits_for_the_settle_watch_and_keeps_its_error(tmp_path, monkeypatch):
    from obench import catalog, cli, conductor
    from obench.backends import fake
    from obench.rundir import RunDir, read_json
    from obench.select import Selection
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), cat)
    conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-ING-01", query="Q7", system="os"), runs,
                  run_id="st1", report=False)
    rd = RunDir(runs, "st1")
    monkeypatch.setattr(ingest, "start_settle_watch", _slow_settle_watch)
    assert conductor.rerun(runs, "st1", "r1-TC-ING-01-os")["status"] == "done"
    ad = rd.attempt_dir("r1-TC-ING-01-os")
    assert ad.endswith("a2") and os.path.exists(os.path.join(ad, "settle.json"))      # written before rerun returned

    def boom(*a):
        raise RuntimeError("no reader")
    monkeypatch.setattr(ingest, "start_settle_watch", boom)
    conductor.rerun(runs, "st1", "r1-TC-ING-01-os")
    res = read_json(os.path.join(rd.attempt_dir("r1-TC-ING-01-os"), "result.json"))
    assert res["settle_watch_error"] == "RuntimeError: no reader"
