# SPDX-License-Identifier: Apache-2.0
"""Quick mode (D-73): tier override, partitions, the quick job on leased stacks, registry and leases, the command
queue, unit budgets and progress.json."""
import json
import os
import time
from pathlib import Path

import pytest
import yaml

from obench.campaign import commands, engine as eng_mod, quick, registry

from test_campaign import FakeEngine, eng, fake_env  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[2]
QSPEC = ROOT / "campaigns" / "quick-v1.yaml"


def _plan():
    from obench.cli import load_plan
    return load_plan(str(ROOT / "plans" / "quick.yaml"))[0]


# ------------------------------------------------------------------ plan and partitions
def test_quick_plan_budgets_and_tier_override():
    from obench.select import Selection, build_steps
    p = _plan()
    assert p.doc["budget_factor"] == 3 and all((t.params or {}).get("budget_s") for t in p.tests)
    sel = Selection.from_args(only="TC-ING-01,TC-SER-01", round_index=1, tier="S")
    keys = [s.key for s in build_steps(p, sel)]
    assert keys == ["r1-TC-ING-01", "r1-TC-SER-01"] and sel.tier == "S"


def test_partitions_closed_packed_and_interleaved():
    p = _plan()
    q = quick.partitions(p, ["XS", "S"], 2)
    assert [x["tier"] for x in q][:2] == ["XS", "S"]
    deps = quick.deps_of(p)
    assert not deps["TC-CON-02"]           # quick sweeps use a fixed capacity (aa75683), no TC-SER-01 read
    assert {"TC-ING-01", "TC-CON-01"} <= deps["TC-MIX-01"]
    for tier in ("XS", "S"):
        groups = [x for x in q if x["tier"] == tier]
        assert len(groups) == 2
        allt = set().union(*[set(g["tests"]) for g in groups])
        want = {t.id for t in p.tests if not t.optional and tier in (t.params.get("quick_tiers") or [tier])}
        assert allt == want
        for g in groups:
            for t in g["tests"]:
                assert deps[t] <= set(g["tests"])
        assert "TC-ENV-01" in groups[0]["tests"] and "TC-ENV-01" not in groups[1]["tests"]
    assert "TC-SCL-01" not in set().union(*[set(g["tests"]) for g in q if g["tier"] == "S"])
    b = [x["budget_s"] for x in q if x["tier"] == "S"]
    assert max(b) < 1.6 * min(b)


# ------------------------------------------------------------------ the quick job
@pytest.fixture
def qeng(tmp_path):
    home = tmp_path / "qhome"
    src_env = tmp_path / "hl" / "env.json"
    src_env.parent.mkdir(parents=True)
    src_env.write_text(json.dumps(fake_env("ra")))
    (src_env.parent / "known_hosts").write_text("")
    b = {"campaign_id": "q", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/q/", "ssh_cidrs": ["198.51.100.9/32"], "registry": str(tmp_path / "campaigns.json"),
         "persistent": True,
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a", "lease": "always", "env_from": str(src_env)},
                    "C": {"run_id": "rc", "account": "b", "lease": "signal", "env_from": str(src_env)}}}
    bp = tmp_path / "qb.yaml"
    bp.write_text(yaml.safe_dump(b))
    e = FakeEngine(str(QSPEC), str(bp), log=lambda m: None)
    e.launched = []
    e.launch_report = lambda cmd, cwd, log: (e.launched.append(cmd), os.getpid())[1]
    return e


def _done_summary(cr, tests, status="done"):
    units = [{"unit": "r1-%s-os" % t, "test": t, "system": "os", "status": status, "duration_s": 3.0,
              "gates_failed": [], "error": None} for t in tests]
    return json.dumps({"run": cr, "done": "EXIT=0", "state": "archived", "units": units, "observed_at": "x",
                       "units_status": {u["unit"]: {"status": status} for u in units}, "report": None})


def test_quick_job_leases_runs_groups_and_merges_reports(qeng):
    j = qeng.spec.job("quick")
    js = qeng.state["jobs"]["quick"]
    qeng.remote = {"prep.done": "PREP=ok code abc"}
    qeng.step(j)                                     # pending -> running, A leased (always), C not yet
    assert js["phase"] == "running" and js["stacks"]["A"]["state"] in ("preparing", "new")
    assert "C" not in js["stacks"] or js["stacks"]["C"]["state"] == "unleased"
    reg = json.loads(Path(qeng.bind["registry"]).read_text())
    assert reg["leases"][0]["stack"] == "ra" and reg["leases"][0]["leased_to"] == "quick-v1"
    qeng.step(j)
    qeng.step(j)
    assert js["stacks"]["A"]["state"] == "running"
    cr = js["stacks"]["A"]["current"]
    sh = next((qeng.home / "stacks" / "ra").glob("run-quick-*.sh")).read_text()
    assert "--plan ../plans/quick.yaml --tier XS --round-index 1 --only TC-ENV-01" in sh
    assert "obench.campaign.dropattempt" in sh
    upd = [x for x in qeng.ssh_log if "env-run.json" in x and "round_targets" in x][-1]
    assert "obench-logs-q-xs" in upd and '"os_procs": 96' in upd
    qeng.state["signals"]["lease-C@t"] = eng_mod.iso()   # a second stack joins
    for _ in range(3):
        qeng.step(j)
    assert js["stacks"]["C"]["state"] == "running"
    # finish every group as it comes
    for _ in range(12):
        for lg, st in js["stacks"].items():
            if st.get("state") == "running":
                cr = st["current"]
                qeng.remote = {"quicksum ~/runs/%s" % cr: _done_summary(cr, js["parts"][cr]["tests"]),
                               "prep.done": "PREP=ok code abc"}
                qeng.step(j)
        if js["phase"] == "reporting":
            break
    # the merged full report is a tracked step: building -> ready, and only then is the job done
    assert js["phase"] == "reporting" and js["report"]["state"] == "building" and qeng.launched
    assert "obench.campaign.quickreport" in " ".join(qeng.launched[0])
    task = json.loads((Path(js["report"]["work"]) / "task.json").read_text())
    assert set(task["tiers"]) == {"XS", "S"} and task["run_label"] == "run-1"
    assert not (qeng.home / "www" / "quick-S.html").exists()          # no status table in place of the report
    from obench.campaign.status import build
    assert build(qeng)["jobs"][0]["report"]["state"] == "building"
    files = [{"tier": "S", "path": "quick-S/index.html", "s3": None, "bytes": 5, "sha256": "0" * 64}]
    (Path(js["report"]["work"]) / "progress.json").write_text(json.dumps(
        {"state": "ready", "step": "uploading", "ended": "2026-11-08T04:00:00Z", "files": files}))
    qeng.step(j)
    assert js["phase"] == "done" and js["report"]["state"] == "ready" and js["report"]["files"] == files
    assert js["reports"]["S"]["html"] == "quick-S/index.html"
    assert set(js["reports"]) == {"XS", "S"}
    rep = json.loads((qeng.home / "www" / "quick-S.json").read_text())
    assert rep["stamp"].startswith("QUICK MODE") and {p["stack"] for p in rep["partitions"]} <= {"A", "C"}
    assert all(u["stack"] in ("A", "C") for u in rep["units"])
    out = build(qeng)
    row = out["jobs"][0]
    assert row["report"]["state"] == "ready" and row["report"]["files"][0]["sha256"] == "0" * 64
    assert row["parts"] and row["reports"]["XS"]["counts"] and row["leases"]["A"]["state"] == "idle"
    p0 = row["parts"][0]
    for k in ("id", "tier", "stack", "account", "conductor_run", "budget_s", "started", "ended", "exit", "conductor",
              "observed_at", "progress", "units_status", "units", "units_done", "current", "eta_at", "eta_basis",
              "report_s3"):
        assert k in p0, k
    assert p0["units_status"][0]["side"] == "os" and p0["units_status"][0]["status"] == "done"
    assert row["units"] == row["units_done"] > 0 and row["units_status"][0]["stack"] in ("A", "C")


def test_report_over_budget_fails_with_an_alert(qeng):
    j = qeng.spec.job("quick")
    js = qeng.state["jobs"]["quick"]
    qeng.step(j)
    js["parts"] = {}
    from obench.cli import load_plan
    quick.start_report(qeng, j, js, load_plan(str(ROOT / "plans" / "quick.yaml"))[0])
    assert js["phase"] == "reporting" and js["report"]["budget_s"] == quick.REPORT_BUDGET_S
    js["report"]["started"] = "2026-01-01T00:00:00Z"
    qeng.step(j)
    assert js["phase"] == "done" and js["report"]["state"] == "failed" and "budget" in js["report"]["error"]
    ev = [e for e in qeng.state["events"] if e["kind"] == "report_failed"]
    assert ev and ev[-1]["level"] == "alert"


def test_owner_engine_skips_leased_stack(eng, tmp_path):  # noqa: F811
    regp = tmp_path / "reg.json"
    regp.write_text(json.dumps({"campaigns": [], "leases": [{"stack": "rd", "leased_to": "quick-v1",
                                                             "since": "t"}]}))
    eng.bind["registry"] = str(regp)
    j = eng.spec.job("t0-r2")
    eng.cap = {"a": 0, "b": 200}
    eng.step(j)
    js = eng.state["jobs"]["t0-r2"]
    assert js["phase"] == "pending" and "leased to quick-v1" in js["note"]
    registry.upsert(eng)
    d = json.loads(regp.read_text())
    assert d["campaigns"][0]["id"] == "headline-v1" and d["leases"]


# ------------------------------------------------------------------ commands
def _cmd(action, target, params=None, nonce=None, **kw):
    c = {"action": action, "target": target, "params": params or {}, "nonce": nonce or ("n%013d" % time.time_ns()),
         "requested_at": eng_mod.iso(), "requested_by_ip": "198.51.100.9"}
    c.update(kw)
    return json.dumps(c).encode()


def test_commands_validate_apply_and_audit(qeng):
    j = qeng.spec.job("quick")
    qeng.remote = {"prep.done": "PREP=ok code abc"}
    qeng.step(j)
    assert commands.handle(qeng, _cmd("hold", "quick", {"reason": "x"}), "local") == "applied"
    assert any(k.startswith("hold-quick@cmd-") for k in qeng.state["signals"])
    n = "nonce-0000000001"
    assert commands.handle(qeng, _cmd("lease", "C", nonce=n), "s3") == "applied"
    assert commands.handle(qeng, _cmd("lease", "C", nonce=n), "s3") == "rejected"          # nonce reuse
    assert commands.handle(qeng, _cmd("rm", "quick"), "s3") == "rejected"                   # not allowlisted
    assert commands.handle(qeng, b'{"action": "hold", "target": "quick", "x": 1}', "s3") == "rejected"
    assert commands.handle(qeng, b"not json", "s3") == "rejected"
    assert commands.handle(qeng, _cmd("hold", "nosuchjob"), "s3") == "rejected"
    assert commands.handle(qeng, _cmd("teardown", "quick", {"confirm": "quick"}), "s3") == "rejected"
    old = _cmd("hold", "quick", requested_at="2020-01-01T00:00:00Z")
    assert commands.handle(qeng, old, "s3") == "rejected"
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "XS", "only": ["TC-MIX-01"]}), "s3") == \
        "applied"
    part = qeng.state["jobs"]["quick"]["queue"][0]
    assert {"TC-MIX-01", "TC-ING-01", "TC-CON-01"} <= set(part["tests"])    # CON-01 at a fixed capacity
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "M", "only": ["TC-MIX-01"]}), "s3") == \
        "rejected"
    assert commands.handle(qeng, _cmd("run-test", "quick", {"tier": "XS", "only": ["$(id)"]}), "s3") == "rejected"
    lines = (qeng.home / "state" / "audit.jsonl").read_text().splitlines()
    assert len(lines) == 12 and json.loads(lines[1])["result"] == "applied"
    assert json.loads((qeng.home / "www" / "audit.json").read_text())[-1]["result"] == "rejected"
    inbox = qeng.home / "inbox"
    inbox.mkdir()
    (inbox / "1.json").write_bytes(_cmd("hold", "quick"))
    commands.poll(qeng)
    assert (inbox / "processed" / "1.json").exists()


# ------------------------------------------------------------------ conductor: budgets and progress
def test_bounded_stops_an_overrunning_unit():
    from obench.conductor import UnitOverBudget, bounded
    assert bounded(lambda: 5, 1.0) == 5
    with pytest.raises(UnitOverBudget):
        bounded(lambda: time.sleep(3), 0.2, 0.1)
    with pytest.raises(ValueError):
        bounded(lambda: (_ for _ in ()).throw(ValueError("x")), 1.0)


def test_an_over_budget_unit_is_told_to_stop():
    """The abandoned executor sees the unit's stop flag and ends: no load behind the next unit."""
    import threading
    from obench.conductor import UnitOverBudget, bounded
    stop, ended = threading.Event(), threading.Event()

    def unit():
        while not stop.wait(0.01):
            pass
        ended.set()
    assert bounded(lambda: 7, 1.0, 0.5, threading.Event()) == 7          # in budget: unchanged
    with pytest.raises(UnitOverBudget):
        bounded(unit, 0.2, 0.1, stop)
    assert ended.wait(2)


def test_open_loop_and_serial_pass_end_on_the_stop_flag():
    import threading
    from obench import catalog, cli
    from obench.backends import fake
    from obench.clock import RealClock
    from obench.drivers.common import Item, UnitCtx, UnitStopped, run_open_loop, serial_pass
    from obench.rundir import Requests, RunDir
    from obench.select import Selection, build_steps
    cat = catalog.load()
    plan, _ = cli.load_plan(os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), cat)
    st = [s for s in build_steps(plan, Selection.from_args(only="TC-CON-01", system="ch")) if not s.prereq][0]
    env = fake.fake_env()
    env["fake"] = {"latency_scale": {"ch": 0.01}}
    clk = RealClock()
    env = dict(env, _clock=clk, _catalog=cat, targets={"os_logs": "a", "os_spans": "b", "os_qlogs": "c"})
    stop = threading.Event()
    ctx = UnitCtx(run=RunDir("/tmp", "x"), plan=plan, cat=cat, env=env, step=st, system="ch", unit="u", ad="/tmp",
                  clock=clk, rq=Requests(), stop=stop)
    be = ctx.backend("ch")
    lit = dict(t0="2026-01-07 23:00:00", t1="2026-01-08 00:00:00", os_logs="a")
    items = [Item(t=0.05 * k, qid="S1", lit=lit, step="s") for k in range(200)]       # a 10 s schedule
    threading.Timer(0.5, stop.set).start()
    t0 = time.monotonic()
    with pytest.raises(UnitStopped):
        run_open_loop(ctx, be, items, 5.0, 8, 10.0)
    assert time.monotonic() - t0 < 4 and ctx.rq.n_rows < 100
    with pytest.raises(UnitStopped):
        serial_pass(ctx, be, ["S1"], {"warmup": 1, "min_iter": 1, "max_iter": 2})


def test_a_remote_unit_has_a_remote_side_time_limit(monkeypatch, tmp_path):
    from obench import remote
    calls = []

    class P:
        returncode, stdout, stderr = 0, '{"result": {}, "requests": 0}\n', ""
    monkeypatch.setattr(remote.subprocess, "run", lambda a, **k: (calls.append(a), P())[1])
    monkeypatch.setattr(remote, "_rsync", lambda *a, **k: None)
    env = {"_path": "/e.json", "intra_key": {"file": "/k"}}
    ad = str(tmp_path / "a1")
    os.makedirs(ad)
    remote.exec_unit(env, "h", str(tmp_path), "r", "s", "u", "os", ad, timeout_s=160, limit_s=100)
    assert " && timeout -k 30 130 /opt/obench/venv/bin/python -m obench.remote --env /e.json" in calls[-1][-1]
    remote.exec_unit(env, "h", str(tmp_path), "r", "s", "u", "os", ad)
    assert " && /opt/obench/venv/bin/python -m obench.remote --env /e.json --runs " in calls[-1][-1]


def test_progress_doc_has_contract_fields(tmp_path):
    from obench.conductor import ProgressWriter
    from obench.rundir import RunDir

    class C:
        import threading
        lock = threading.Lock()
        running = {"r1-TC-SER-01-os": {"started": "2026-11-08T00:00:00Z", "t0": time.time(), "budget_s": 120,
                                       "step": "r1-TC-SER-01", "rq": None}}
        run = RunDir(str(tmp_path), "rq1")
    import os
    os.makedirs(C.run.path)
    pw = ProgressWriter(C)
    pw.write()
    d = json.loads(Path(C.run.p("progress.json")).read_text())
    for k in ("schema", "run", "written_at", "conductor_pid", "state", "step", "unit", "unit_started_at",
              "phase_detail", "counters", "targets", "budget_s", "eta_unit_at", "eta_basis"):
        assert k in d
    assert d["schema"] == "obench-progress/1" and d["unit"] == "r1-TC-SER-01-os" and d["eta_unit_at"]
    assert d["counters"]["rows_done"] is None


def test_start_campaign_starts_a_new_run_after_done(qeng):
    j = qeng.spec.job("quick")
    js = qeng.state["jobs"]["quick"]
    qeng.remote = {"prep.done": "PREP=ok code abc"}
    qeng.step(j)
    qeng.set_phase("quick", "done", "x")
    js["parts"] = {"c1": {"id": "xs-g0", "n": 1}}
    js["seq"] = 4
    assert commands.handle(qeng, _cmd("start-campaign", "quick-v1"), "local") == "applied"
    assert js["phase"] == "pending" and len(js["previous_runs"]) == 1 and not js.get("parts")
    qeng.step(j)
    assert js["phase"] == "running"
    for _ in range(3):
        qeng.step(j)
    assert all(int(cr.rsplit("-", 1)[1]) > 4 for cr in js["parts"])
    q = quick.partitions(_plan(), ["XS", "S"], 2, qualify_once=True)
    s_tests = set().union(*[set(g["tests"]) for g in q if g["tier"] == "S"])
    assert "TC-ENV-01" not in s_tests and "COMPAT" in s_tests


def test_datascan_after_prep_alerts_on_old_data(qeng):
    j = qeng.spec.job("quick")
    js = qeng.state["jobs"]["quick"]
    scan = {"at": "t", "os": {"obench-logs-r1": {"docs": 5, "known_hits": 5}}, "ch": {}, "old": ["obench-logs-r1"],
            "errors": []}
    qeng.remote = {"prep.done": "PREP=ok code abc", "obench.campaign.datascan": json.dumps(scan)}
    for _ in range(3):
        qeng.step(j)
    st = js["stacks"]["A"]
    assert st["datascan"]["old"] == ["obench-logs-r1"] and st["datascan"]["os_indexes"] == 1
    ev = [e for e in qeng.state["events"] if e["kind"] == "old_data"]
    assert ev and ev[0]["level"] == "alert" and "obench-logs-r1" in ev[0]["text"]
    kf = qeng.home / "stacks" / "ra" / "known-accounts.txt"
    assert oct(kf.stat().st_mode & 0o777) == "0o600"
    assert not any("known-accounts" in c and "--known-file" not in c and "rm -f" not in c for c in qeng.ssh_log)


# ------------------------------------------------------------------ own stacks (campaigns/quick-fresh.yaml)
@pytest.fixture
def feng(tmp_path):
    b = {"campaign_id": "fq", "home": str(tmp_path / "fhome"), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/fq/", "ssh_cidrs": ["198.51.100.9/32"], "registry": str(tmp_path / "campaigns.json"),
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {"Q1": {"run_id": "fqq1", "prefer": ["a"]}, "Q2": {"run_id": "fqq2", "prefer": ["a"]}}}
    bp = tmp_path / "fb.yaml"
    bp.write_text(yaml.safe_dump(b))
    e = FakeEngine(str(ROOT / "campaigns" / "quick-fresh.yaml"), str(bp), log=lambda m: None)
    e.cap = {"a": 40}
    e.launched = []
    e.launch_report = lambda cmd, cwd, log: (e.launched.append(cmd), os.getpid())[1]
    return e


def test_quick_fresh_deploys_runs_reports_and_tears_down(feng):
    j = feng.spec.job("quick")
    js = feng.state["jobs"]["quick"]
    assert j.params["deploy"] and j.teardown and feng.spec.doc["topology"] == "smoke"
    feng.remote = {"prep.done": "PREP=ok code abc"}
    feng.step(j)                                     # pending -> running; Q1 deploys, Q2 waits (40 free, 28 reserved by Q1)
    assert js["phase"] == "running" and js["stacks"]["Q1"]["state"] == "deploying"
    assert js["stacks"]["Q2"]["state"] == "undeployed" and "vCPU" in js["stacks"]["Q2"]["note"]
    assert "obench.env deploy --topology smoke --run-id fqq1" in js["stacks"]["Q1"]["deploy"]["cmd"]
    assert not json.loads(Path(feng.bind["registry"]).read_text() if Path(feng.bind["registry"]).exists()
                          else '{"leases": []}').get("leases")
    feng.cap = {"a": 300}
    for _ in range(6):
        feng.step(j)
    assert all(st["state"] in ("running", "idle") for st in js["stacks"].values()), js["stacks"]
    assert {p["tier"] for p in js["parts"].values()} == {"XS", "S"}
    for _ in range(12):
        for st in js["stacks"].values():
            if st.get("state") == "running":
                cr = st["current"]
                feng.remote = {"quicksum ~/runs/%s" % cr: _done_summary(cr, js["parts"][cr]["tests"]),
                               "prep.done": "PREP=ok code abc"}
        feng.step(j)
        if js["phase"] == "reporting":
            break
    assert js["phase"] == "reporting"
    (Path(js["report"]["work"]) / "progress.json").write_text(json.dumps(
        {"state": "ready", "step": "uploading", "ended": "2026-11-08T04:00:00Z", "files": []}))
    feng.step(j)                                     # report ready -> tearing_down
    assert js["phase"] == "tearing_down"
    feng.step(j)                                     # teardown started on both stacks
    assert {st["state"] for st in js["stacks"].values()} == {"tearing_down"}
    assert all("obench.env teardown" in st["teardown"]["cmd"] and "obench.env verify" in st["teardown"]["cmd"]
               for st in js["stacks"].values())
    feng.step(j)
    assert js["phase"] == "done" and {st["state"] for st in js["stacks"].values()} == {"gone"}
    assert any(e["kind"] == "job_finished" and "verified empty" in e["text"] for e in feng.state["events"])
    from obench.campaign.status import build
    assert build(feng)["jobs"][0]["quick_notes"][0].startswith("Sweeps, holds and peaks")
    # a new run deploys again
    assert quick.reset(feng, j, js) == 1 and {st["state"] for st in js["stacks"].values()} == {"undeployed"}


def test_command_that_raises_while_applied_is_audited_failed(qeng, monkeypatch):
    def boom(e, c):
        raise TimeoutError("ssh timed out")
    monkeypatch.setattr(commands, "apply", boom)
    assert commands.handle(qeng, _cmd("stop", "quick", nonce="nonce-fail-0001"), "local") == "failed"
    last = json.loads((qeng.home / "state" / "audit.jsonl").read_text().splitlines()[-1])
    assert last["result"] == "failed" and "TimeoutError: ssh timed out" in last["reason"]
    assert last["command"]["nonce"] == "nonce-fail-0001"
    assert "nonce-fail-0001" in json.loads((qeng.home / "state" / "nonces.json").read_text())
    assert not list((qeng.home / "state").glob(".nonces*"))


def test_engine_loop_survives_a_status_build_error(qeng, monkeypatch):
    from obench.campaign import status as status_mod
    logged = []
    qeng.log = logged.append
    qeng.save = lambda upload=False: None
    qeng.step = lambda job: None

    def bad(e):
        raise KeyError("phase")
    monkeypatch.setattr(status_mod, "build", bad)
    qeng.run(once=True)
    assert any(m.startswith("status: KeyError") for m in logged)
