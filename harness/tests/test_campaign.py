# SPDX-License-Identifier: Apache-2.0
"""Campaign engine, loader sweep rule, multi-client load summary and --round-index selection (no AWS)."""
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from obench.campaign import engine as eng_mod
from obench.campaign.spec import load_spec
from obench.loaders import multi
from obench import sweep

ROOT = Path(__file__).resolve().parents[2]
SPEC_LIVE = ROOT / "campaigns" / "headline-v1.yaml"


def _full_scope_spec() -> Path:
    """The headline spec with the T0 rounds at their full scope (headline-T0 plus the post-plan): the engine tests
    exercise every phase; the live spec runs the reduced M-core plan (D-78), checked in test_d77_saturation."""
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


SPEC = _full_scope_spec()


# ------------------------------------------------------------------ spec and selection
def test_spec_loads_and_orders():
    sp = load_spec(str(SPEC))
    ids = [j.id for j in sp.jobs]
    assert ids[:2] == ["rehearsal", "sweep"]
    assert sp.job("t0-r2").round == 2 and sp.job("t0-r2").loader_from == ["sweep", "sweep-pb"]
    assert sp.job("repro").needs == ["t0-r1", "t0-r2", "t0-r3"]


def test_spec_cycle_rejected(tmp_path):
    doc = {"schema": "obench-campaign/1", "name": "x", "jobs": [
        {"id": "a", "kind": "round", "stack": "A", "needs": ["b"]},
        {"id": "b", "kind": "round", "stack": "B", "needs": ["a"]}]}
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="cycle"):
        load_spec(str(p))


def _keys(round_index):
    from obench.cli import load_plan
    from obench.select import Selection, build_steps
    plan, _ = load_plan(str(ROOT / "plans" / "headline-T0.yaml"))
    return [s.key for s in build_steps(plan, Selection(round_index=round_index))]


def test_round_index_selection():
    r1, r2, r3 = _keys(1), _keys(2), _keys(3)
    for keys, r in ((r1, 1), (r2, 2), (r3, 3)):
        assert all(k.startswith("r%d-" % r) for k in keys)
        for t in ("TC-ENV-01", "TC-ENV-04", "COMPAT", "TC-CAL-01", "TC-ING-01", "TC-SER-01"):
            assert "r%d-%s" % (r, t) in keys
    assert "r1-TC-AA-01" in r1 and "r1-TC-SCL-01" in r1
    assert not any(t in k for k in r2 for t in ("TC-AA-01", "TC-SCL-01", "TC-SOAK-01", "TC-LIM-01"))
    assert "r3-TC-SOAK-01" in r3 and "r3-TC-LIM-01" in r3 and "r3-TC-CAP-01" in r3
    assert "r1-TC-SOAK-01" not in r1


# ------------------------------------------------------------------ multi-client load
def test_interleave_deal_split():
    jobs = multi.interleave({"logs": ["l1", "l2", "l3"], "spans": ["s1"], "qlogs": ["q1", "q2"]})
    assert jobs[:3] == [("logs", "l1"), ("spans", "s1"), ("qlogs", "q1")]
    assert len(jobs) == 6
    a, b = multi.deal(jobs, 2)
    assert len(a) == 3 and len(b) == 3 and set(a).isdisjoint(b)
    assert multi.split_conc(25, 2) == [13, 12]


def _w(p, recs):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))


def test_summarize_os_window(tmp_path):
    t0 = 1000.0
    recs = [{"t": t0 + i, "lat": 0.5, "index": "ix-logs" if i % 2 else "ix-spans", "docs": 100, "bytes": 10000,
             "code": 200, "items_429": 0, "items_err": 0} for i in range(0, 100)]
    recs.append({"t": t0 + 50.5, "lat": 1.0, "index": "ix-logs", "docs": 100, "bytes": 10000, "code": 429})
    recs.append({"t": t0 + 51.5, "lat": 1.0, "index": "ix-logs", "docs": 100, "bytes": 10000, "code": 200,
                 "items_429": 10, "items_err": 2})
    _w(tmp_path / "client-cli-a" / "bulks-1.jsonl", recs)
    _w(tmp_path / "client-cli-a" / "cpu.jsonl", [{"t": t0 + 20 + i, "cpu_pct": 40.0} for i in range(40)])
    _w(tmp_path / "client-cli-b" / "cpu.jsonl", [{"t": t0 + 20 + i, "cpu_pct": 60.0} for i in range(40)])
    s = multi.summarize(str(tmp_path), "os", t0 + 20, t0 + 60)
    assert s["window_s"] == 40
    # 40 good bulks of 100 docs + one of 88 accepted docs over 40 s
    assert abs(s["rows_per_s"] - (40 * 100 + 88) / 40) < 1e-6
    assert s["throttled_429"] == 11 and s["errors"] == 2
    assert s["client_cpu_max_avg_pct"] == 60.0
    assert set(s["per_target"]) == {"ix-logs", "ix-spans"}


def test_summarize_ch_spreads_insert_rows(tmp_path):
    _w(tmp_path / "client-cli-b" / "inserts.jsonl", [
        {"t0": 0.0, "t": 100.0, "lat": 100.0, "target": "logs", "rows": 1000, "bytes": 1000, "status": 200},
        {"t0": 50.0, "t": 60.0, "lat": 10.0, "target": "spans", "rows": 10, "bytes": 10, "status": 500,
         "error": "x"}])
    s = multi.summarize(str(tmp_path), "ch", 25.0, 75.0)
    assert abs(s["rows_per_s"] - 10.0) < 1e-9      # half the insert's rows inside the window, 50 s
    assert s["errors"] == 1


# ------------------------------------------------------------------ sweep rule
def _step(conc, rows, ok=True, mb=10, cpu=30.0):
    return {"step": "os-c%d-b%g" % (conc, mb), "conc": conc, "bulk_mb": mb, "rule_ok": ok,
            "summary": {"rows_per_s": rows, "client_cpu_max_avg_pct": cpu}}


def test_sweep_best_and_extension():
    st = [_step(24, 70e3), _step(48, 120e3), _step(72, 150e3), _step(96, 170e3)]
    assert sweep.best_of(st)["conc"] == 96
    assert sweep.next_point(st, 24, 2) == 144          # best at the top edge: extend by max(grid step, best/2)
    st.append(_step(144, 160e3))
    assert sweep.best_of(st)["conc"] == 96 and sweep.next_point(st, 24, 2) is None
    st2 = [_step(24, 100e3), _step(48, 90e3), _step(72, 80e3)]
    assert sweep.next_point(st2, 24, 2) == 12           # best at the bottom edge: halve
    st3 = [_step(24, 100e3, ok=False), _step(48, 200e3, ok=False)]
    assert sweep.best_of(st3) is None and sweep.next_point(st3, 24, 2) == 12
    st4 = [_step(24, 70e3), _step(48, 300e3, ok=False)]   # 48 fails the rule (errors or CPU): no extension
    assert sweep.best_of(st4)["conc"] == 24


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
    e = FakeEngine(str(SPEC), str(bp), log=lambda m: None)
    e._bp = str(bp)
    return e


def test_placement_queues_without_capacity_and_reserves(eng):
    j = eng.spec.job("t0-r1")
    eng.cap = {"a": 120, "b": 0}
    eng.step(j)
    assert eng.state["jobs"]["t0-r1"]["phase"] == "deploying"
    js = eng.state["jobs"]["t0-r1"]
    assert js["account"] == "a"
    assert eng.reserved("a") == 112          # counted until its instances are visible to describe-instances
    j2 = eng.spec.job("t0-r2")
    eng.cap = {"a": 0, "b": 0}
    eng.step(j2)
    assert eng.state["jobs"]["t0-r2"]["phase"] == "queued" and "queued_since" in eng.state["jobs"]["t0-r2"]


def test_round_job_waits_for_frozen_setting_then_runs(eng):
    j = eng.spec.job("t0-r2")
    eng.cap = {"a": 0, "b": 200}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(4):
        eng.step(j)
    js = eng.state["jobs"]["t0-r2"]
    assert js["account"] == "b" and js["phase"] == "ready"
    eng.step(j)
    assert js["phase"] == "ready" and "waiting for the loader setting" in js.get("note", "")
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 24}}
    eng.step(j)
    assert js["phase"] == "ready"                     # sweep-pb not frozen yet
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 96, "bulk_mb": 10, "prebuilt": True}}
    eng.step(j)
    assert js["phase"] == "running"
    upd = [c for c in eng.ssh_log if "env-run.json" in c and "loader" in c]
    assert upd and '"os_procs": 96' in upd[-1] and '"ch_procs": 24' in upd[-1] and "concurrent_targets" in upd[-1]
    assert '"prebuilt": true' in upd[-1] and "datasets/v3/M/42/os-bulk" in upd[-1] and '"d2"' in upd[-1]
    assert js["record"]["loader_setting"]["os"]["conc"] == 96 and js["record"]["round_index"] == 2
    run_sh = (eng.home / "stacks" / "rd" / "run-t0-r2.sh").read_text()
    assert "--round-index 2" in run_sh and "plans/headline-T0.yaml" in run_sh


def test_run_signal_counts_by_exact_name_or_name_at_tag(eng):
    """A run gate opens on `<name>` or `<name>@<tag>` (the same rule as the post-plan signal); a writer that tagged
    its start signal (`rounds-go@gate`) left the rounds in `ready` before this rule."""
    eng.bind["run_signals"] = {"t0-r2": "rounds-go"}
    j = eng.spec.job("t0-r2")
    eng.cap = {"a": 0, "b": 200}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 24}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 96, "bulk_mb": 10, "prebuilt": True}}
    for _ in range(5):
        eng.step(j)
    js = eng.state["jobs"]["t0-r2"]
    assert js["phase"] == "ready" and "rounds-go" in js["note"]
    for near in ("rounds-gox", "rounds-go-x@gate", "rounds-g@gate"):
        eng.state["signals"][near] = eng_mod.iso()
        eng.step(j)
        assert js["phase"] == "ready", near
    eng.state["signals"]["rounds-go@gate"] = eng_mod.iso()
    eng.step(j)
    assert js["phase"] == "running"
    assert eng.signal_given("rounds-go") and not eng.signal_given("rounds")
    eng.state["signals"] = {"rounds-go": eng_mod.iso()}
    assert eng.signal_given("rounds-go")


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


def test_one_auto_resume_then_halt(eng):
    """A conductor that ended without a halt decision of its own (it crashed mid-step) is resumed once."""
    j = _to_running(eng, "t0-r1")
    crashed = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-SER-01", "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=1\n---\n%s\n---\n" % crashed}
    eng.step(j)
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "running" and js["resumes"] == 1
    assert any("RESUME=--resume" in c for c in eng.ssh_log)
    eng.step(j)
    assert js["phase"] == "halted" and js["history"][-1]["note"].startswith("second halt")
    assert any(e["kind"] == "halted" for e in eng.state["events"])


def test_failed_units_halt_is_not_resumed(eng):
    """The halt rule "N failed units" fires again after the next step of a resume (failed units are not rerun):
    the job halts at once, names the failed units and the rerun signal, and nothing is launched."""
    j = _to_running(eng, "t0-r1")
    st = json.dumps({"state": "halted", "halted": {"reason": "2 failed units", "step": "r1-TC-DSH-01"},
                     "failed_units": 2, "steps": [
                         {"key": "r1-TC-CAL-01", "round": 1, "status": "invalid", "units": ["r1-TC-CAL-01-ch"],
                          "units_result": [{"unit": "r1-TC-CAL-01-ch", "status": "failed"}]},
                         {"key": "r1-TC-DSH-01", "round": 1, "status": "invalid", "units": ["r1-TC-DSH-01-ch"],
                          "units_result": [{"unit": "r1-TC-DSH-01-ch", "status": "invalid",
                                            "gates_failed": ["G-08"]}]}]})
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    eng.step(j)
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "halted" and js["resumes"] == 0
    note = js["history"][-1]["note"]
    assert "r1-TC-CAL-01-ch, r1-TC-DSH-01-ch" in note and "rerun-t0-r1@" in note
    assert sum("RESUME=--resume" in c for c in eng.ssh_log) == n0
    assert not any(e["kind"] == "auto_resume" for e in eng.state["events"])
    # an explicit binding keeps the old behaviour (one automatic resume)
    j2 = _to_running(eng, "t0-r2")
    eng.bind["resume_failed_units_halt"] = True
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j2)
    assert eng.state["jobs"]["t0-r2"]["phase"] == "running" and eng.state["jobs"]["t0-r2"]["resumes"] == 1


def test_engine_keeps_running_while_a_job_is_halted(eng):
    """A halted job waits for an operator (restart or rerun signal, dashboard command), so the engine does not exit
    while one is halted; it exits once every job is done, failed to deploy or was rejected, and the merged report
    of that job set has been built (D-113)."""
    from obench.campaign import campreport

    def built():
        eng.state["campaign_report"] = {"state": "ready", "built_from": campreport.built_from(eng)}
    for j in eng.spec.jobs:
        eng.state["jobs"][j.id]["phase"] = "done"
    assert not eng.finished()                      # the merged report is due
    built()
    assert eng.finished()
    eng.state["jobs"]["t0-r1"]["phase"] = "halted"
    assert not eng.finished()
    eng.state["jobs"]["t0-r1"]["phase"] = "rejected"
    eng.state["jobs"]["t0-r2"]["phase"] = "failed_deploy"
    built()
    assert eng.finished()
    eng.state["campaign_report"]["state"] = "building"
    assert not eng.finished()


def test_round_units_status_from_the_conductor_state():
    """The engine publishes a round's finished units at each poll (from state.json), so the dashboard does not
    wait for the archived events. The running step is left to the engine's `current`; a rerun unit ends at its
    rerun time."""
    st = {"steps": [
        {"key": "r1-TC-ENV-02", "status": "done", "started": "2026-01-01T04:50:43Z", "ended": "2026-01-01T04:52:22Z",
         "units": ["r1-TC-ENV-02-ch"], "units_result": [{"unit": "r1-TC-ENV-02-ch", "status": "done",
                                                          "gates_failed": []}]},
        {"key": "r1-TC-CAL-01", "status": "done", "started": "2026-01-01T05:26:52Z", "ended": "2026-01-01T05:27:15Z",
         "units": ["r1-TC-CAL-01-os", "r1-TC-CAL-01-ch"],
         "units_result": [{"unit": "r1-TC-CAL-01-os", "status": "done"}, {"unit": "r1-TC-CAL-01-ch", "status": "done"}],
         "reruns": [{"unit": "r1-TC-CAL-01-ch", "status": "done", "at": "2026-01-01T07:00:00Z"}]},
        {"key": "r1-COMPAT", "status": "running", "started": "2026-01-01T05:30:00Z",
         "units": ["r1-COMPAT-os", "r1-COMPAT-ch"]},
        {"key": "r1-TC-WIN-01", "status": "pending", "units": ["r1-TC-WIN-01-os"]}]}
    rows = {r["unit"]: r for r in eng_mod.round_units_status(st, "cr1")}
    assert set(rows) == {"r1-TC-ENV-02-ch", "r1-TC-CAL-01-os", "r1-TC-CAL-01-ch"}
    assert rows["r1-TC-ENV-02-ch"] == {"unit": "r1-TC-ENV-02-ch", "conductor_run": "cr1", "status": "done",
                                       "started_at": "2026-01-01T04:50:43Z", "ended_at": "2026-01-01T04:52:22Z",
                                       "gates_failed": [], "error": None, "step": "r1-TC-ENV-02"}
    assert rows["r1-TC-CAL-01-ch"]["ended_at"] == "2026-01-01T07:00:00Z" and rows["r1-TC-CAL-01-ch"]["started_at"] is None


def test_gate_halt_is_not_resumed(eng):
    j = _to_running(eng, "t0-r1")
    st = json.dumps({"state": "qual_failed", "halted": {"reason": "TC-ENV-04 did not pass"}, "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j)
    assert eng.state["jobs"]["t0-r1"]["phase"] == "halted" and eng.state["jobs"]["t0-r1"]["resumes"] == 0


def test_finished_run_archives_and_tears_down(eng):
    j = _to_running(eng, "t0-r1")
    st = json.dumps({"state": "archived", "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % st}
    eng.step(j)
    js = eng.state["jobs"]["t0-r1"]
    # D-71: the round's plan ended, so the post-plan runs next on the same stack and load
    assert js["phase"] == "running" and js["post"]["run"] == js["main_conductor_run"] + "-tp"
    sh = (eng.home / "stacks" / js["run"] / "run-t0-r1.sh").read_text()
    assert "--plan ../plans/throughput.yaml --round-index 1 --reuse-load --results-from %s" % js["post"]["after"] in sh
    assert js["conductor_run"] == js["post"]["run"]
    for _ in range(3):
        eng.step(j)
    assert js["post"].get("ended") and any(e["kind"] == "post_plan_finished" for e in eng.state["events"])
    assert js["phase"] == "done"
    assert "rc" in eng.state["stacks"] and eng.state["stacks"]["rc"].get("down")


def test_g01_mismatch_rejects_stack(eng):
    eng.sso = "OpenSearch_3_7_R20261201"
    j = eng.spec.job("sweep")
    eng.step(j)        # existing stack -> checking
    eng.step(j)
    assert eng.state["jobs"]["sweep"]["phase"] == "rejected"
    assert any(e["kind"] == "g01_mismatch" for e in eng.state["events"])


def test_update_in_window_halts_scoring(eng):
    j = _to_running(eng, "t0-r1")
    eng.update = {"UpdateAvailable": True, "NewVersion": "X", "AutomatedUpdateDate": eng_mod.iso(time.time() + 3600)}
    eng.remote = {"cat ~/runs/": "\n---\n{}\n---\nALIVE"}
    eng.step(j)
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "halted" and any("STOP" in c for c in eng.ssh_log)


def test_sweep_freezes_setting(eng):
    j = eng.spec.job("sweep")
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(4):
        eng.step(j)
    assert eng.state["jobs"]["sweep"]["phase"] == "running"
    res = lambda s, c, mb: json.dumps({"system": s, "best": "x", "setting": {"conc": c, "bulk_mb": mb, "step": "x"},
                                       "rule": {}, "steps": []})
    eng.remote = {"sweep.done": "EXIT=0", "sweep-os.json": res("os", 120, 10), "sweep-ch.json": res("ch", 24, 10)}
    eng.step(j)
    assert eng.state["frozen"]["sweep"]["os"]["conc"] == 120
    assert any(e["kind"] == "setting_frozen" for e in eng.state["events"])
    eng.step(j)                                   # archive done; the stack is kept for sweep-pb
    assert eng.state["jobs"]["sweep"]["phase"] == "done" and not eng.state["stacks"].get("rb", {}).get("down")
    pbj = eng.spec.job("sweep-pb")
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(4):
        eng.step(pbj)
    assert eng.state["jobs"]["sweep-pb"]["phase"] == "running"
    sh = (eng.home / "stacks" / "rb" / "run-sweep-pb.sh").read_text()
    assert "--system os" in sh and "--prebuilt" in sh and "--system ch" not in sh and "--grid 96,144,192" in sh
    pres = json.dumps({"system": "os", "best": "y", "setting": {"conc": 192, "bulk_mb": 10, "step": "y",
                                                                "prebuilt": True}, "rule": {}, "steps": []})
    eng.remote = {"sweep.done": "EXIT=0", "sweep-os-pb.json": pres}
    eng.step(pbj)
    assert eng.state["frozen"]["sweep-pb"]["os"]["prebuilt"] is True
    fr = eng.frozen_for(eng.spec.job("t0-r1"))
    assert fr["os"]["conc"] == 192 and fr["ch"]["conc"] == 24 and fr["sources"] == ["sweep", "sweep-pb"]


def test_adopt_stops_at_round_boundary_and_tune_starts(eng):
    j = eng.spec.job("rehearsal")
    exp = {"state": "halted", "halted": {"reason": "STOP file", "before": "r1-TC-STO-01"}, "steps": []}
    eng.remote = {"state.json": json.dumps(exp)}
    eng.step(j)
    assert eng.state["jobs"]["rehearsal"]["phase"] == "running"
    end = {"state": "halted", "halted": {"reason": "STOP file", "before": "r2-TC-ENV-01"}, "steps": []}
    eng.remote = {"state.json": json.dumps(end)}
    eng.step(j)
    assert eng.state["jobs"]["rehearsal"]["phase"] == "done"
    t = eng.spec.job("tune")
    eng.step(t)                                   # no operator signal: the tune job prepares the stack by itself
    assert eng.state["jobs"]["tune"]["phase"] == "preparing"


def test_capacity_failure_requeues_without_spending_the_retry(eng):
    j = eng.spec.job("t0-r3")
    eng.cap = {"a": 0, "b": 200}
    eng.step(j)
    js = eng.state["jobs"]["t0-r3"]
    assert js["phase"] == "deploying"
    (Path(js["deploy"]["dir"]) / "rc").write_text("254")
    (Path(js["deploy"]["dir"]) / "log").write_text("An error occurred (VcpuLimitExceeded) when calling RunInstances")
    eng.step(j)
    assert js["phase"] == "recovering" and js["retries"] == 0
    eng.cap = {"a": 0, "b": 0}
    eng.step(j)
    assert js["phase"] == "queued" and js["account"] is None
    eng.cap = {"a": 200, "b": 0}
    eng.step(j)
    assert js["phase"] == "deploying" and js["account"] == "a"


def test_report_merge_and_campaign_page(tmp_path):
    from obench import cli
    from obench.report.campaign import merge
    runs = [{"categories": {"sre": {"geomean": 0.5}, "lvl2": {"geomean": 2.0}}, "overall": {"geomean": 1.0},
             "per_query": {"Q7": {"ratio": 0.5}}, "ingest": {"os": {"rows_per_s": 100.0}, "ch": {"rows_per_s": 400.0}}},
            {"categories": {"sre": {"geomean": 0.8}, "lvl2": {"geomean": 2.0}}, "overall": {"geomean": 1.0},
             "per_query": {"Q7": {"ratio": 0.8}, "Q11": {"ratio": 1.0}},
             "ingest": {"os": {"rows_per_s": 120.0}, "ch": {"rows_per_s": 380.0}}}]
    mg = merge(runs)
    # D-114: categories over the common query set (Q7), from the catalog, in report order (levels, then use cases)
    from obench.report import categories as CATS
    assert list(mg["categories"]) == CATS.ordered(CATS.of("Q7")) and mg["common"]["ids"] == ["Q7"]
    for v in mg["categories"].values():
        assert abs(v["geomean"] - (0.5 * 0.8) ** 0.5) < 1e-9 and abs(v["spread"] - 1.6) < 1e-9
    assert mg["categories"]["lvl2"]["per_stack_own"] == [2.0, 2.0]     # each round's own-set figure, not merged
    assert mg["queries"]["Q11"]["n"] == 1 and mg["queries"]["Q11"]["spread"] is None
    assert abs(mg["ingest"]["ratio_os_over_ch"] - 110.0 / 390.0) < 1e-9
    # end to end on two fake one-round runs and a fake rehearsal
    plan = str(ROOT / "plans" / "smoke-S.yaml")
    rr = str(tmp_path / "runs")
    for rid in ("s1", "s2", "reh"):
        assert cli.main(["run", "--plan", plan, "--env", "fake", "--runs", rr, "--run-id", rid,
                         "--only", "TC-ING-01,TC-SER-01", "--query", "Q7,Q26,Q19"]) == 0
    out = tmp_path / "camp"
    assert cli.main(["report", "--campaign", rr + "/s1", rr + "/s2", "--rehearsal", rr + "/reh", "--out",
                     str(out), "--post", rr + "/s2"]) == 0
    page = (out / "index.html").read_text()
    assert "Rehearsal (not scored)" in page and "Latency across rounds" in page and "Method notes" in page and "D-80" in page
    d = json.loads((out / "campaign-report.json").read_text())
    assert len(d["runs"]) == 2 and d["rehearsal"]["run_id"] == "reh"


def test_teardown_unverified_then_verified(eng):
    j = _to_running(eng, "t0-r1")
    j.post_plan = None                               # the post-plan path is tested in test_finished_run_...
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)                                  # -> archiving (fake archive rc 0)
    real_bg = eng.bg
    rcs = {"teardown": "4", "verify": "4"}

    def bg(name, cmd, cwd=None):
        rec = real_bg(name, cmd, cwd)
        kind = "teardown" if name.startswith("teardown") else ("verify" if name.startswith("verify") else None)
        if kind:
            (Path(rec["dir"]) / "rc").write_text(rcs[kind])
            (Path(rec["dir"]) / "log").write_text("ExpiredToken: the security token included in the request is expired")
        return rec
    eng.bg = bg
    eng.step(j)                                  # archiving done -> tearing_down
    eng.step(j)                                  # teardown + verify rc 4
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "teardown_unverified"
    assert "rc" not in eng.state["stacks"] or not eng.state["stacks"]["rc"].get("down")
    assert any(e["kind"] == "teardown_unverified" and e["level"] == "alert" for e in eng.state["events"])
    eng.bind["reverify_s"] = 0
    eng.step(j)                                  # starts a re-verify (rc 4 again)
    eng.step(j)
    assert js["phase"] == "teardown_unverified" and js["verify_attempts"] == 1
    rcs["verify"] = "0"
    eng.step(j)                                  # new re-verify, rc 0
    eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


def test_capacity_unknown_places_nothing(eng):
    from obench.env import AwsUnknown
    j = eng.spec.job("t0-r1")

    def boom(acct_key):
        raise AwsUnknown("aws ec2 describe-instances: ExpiredToken")
    eng.capacity = boom
    with pytest.raises(AwsUnknown):
        eng.step(j)
    assert eng.state["jobs"]["t0-r1"]["phase"] == "pending"


def test_state_survives_restart(eng):
    j = eng.spec.job("t0-r1")
    eng.step(j)
    eng.save()
    e2 = FakeEngine(str(SPEC), eng._bp, log=lambda m: None)
    assert e2.state["jobs"]["t0-r1"]["phase"] == eng.state["jobs"]["t0-r1"]["phase"]
    from obench.campaign.status import build
    out = build(e2)
    assert {x["id"] for x in out["jobs"]} >= {"rehearsal", "sweep", "t0-r1", "t0-r2", "t0-r3", "repro"}
    assert (e2.home / "www" / "index.html").exists()


def test_d79_post_plan_waits_for_its_signal_installs_code_then_reruns(tmp_path):
    """The live spec (D-79, D-80): after the M-core plan, t0-r1 waits for d80-go-t0-r1, installs the engine code on
    both clients (code only), then runs plans/m-core-q-d80.yaml on the same load; its stack stays afterwards."""
    e = FakeEngine(str(SPEC_LIVE), eng_fixture_bindings(tmp_path), log=lambda m: None)
    j = _to_running(e, "t0-r1")
    js = e.state["jobs"]["t0-r1"]
    st = json.dumps({"state": "archived", "steps": []})
    pg = json.dumps({"written_at": "2026-11-09T00:00:00Z", "unit": "r1-TC-CON-04-os", "counters": {
        "step": "5%", "offered_rps": 10.5, "step_ok": 120, "step_errors": 0, "p99_ms_60s": 1500.0}})
    e.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n---\n%s\n" % (st, pg)}
    e.step(j)
    assert js["phase"] == "running" and not js.get("post") and "d80-go-t0-r1" in js["note"]
    assert js["progress"]["counters"]["step"] == "5%"
    e.step(j)
    assert not js.get("post")                                   # still waiting: no signal
    e.state["signals"]["d80-go-t0-r1@x"] = eng_mod.iso()
    e.step(j)
    assert js["post_code"]["hash"] and not js.get("post")       # code install started
    sh = (e.home / "stacks" / js["run"] / "code.sh").read_text()
    assert "treehash.py" in sh and "CODE=ok" in sh and "prepare" not in sh
    e.remote = {"code-": "CODE=ok code x", "cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % st}
    e.step(j)
    assert js["post"]["plan"] == "plans/m-core-q-d80.yaml" and js["code_hash"] == js["post_code"]["hash"]
    run_sh = (e.home / "stacks" / js["run"] / "run-t0-r1.sh").read_text()
    assert "--plan ../plans/m-core-q-d80.yaml --round-index 1 --reuse-load --results-from %s" % js["post"]["after"] \
        in run_sh
    for _ in range(3):
        e.step(j)
    assert js["phase"] == "done" and "stack kept" in str(e.state["events"][-1]["text"])
    assert not (e.state["stacks"].get(js["run"]) or {}).get("down")


def eng_fixture_bindings(tmp_path):
    p = tmp_path / "b.yaml"
    if p.exists():
        return str(p)
    home = tmp_path / "home"
    b = {"campaign_id": "t", "home": str(home), "src": str(ROOT), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"},
                      "b": {"account_id": "2", "profile": "pb", "bucket": "b2", "data_bucket": "d2", "subnet": "s2"}},
         "stacks": {"A": {"run_id": "ra", "account": "a"}, "B": {"run_id": "rb", "account": "a", "existing": True},
                    "C": {"run_id": "rc", "prefer": ["b", "a"]}, "D": {"run_id": "rd", "prefer": ["b", "a"]},
                    "E": {"run_id": "re", "prefer": ["b", "a"]}, "R": {"run_id": "rr"},
                    "T1a": {"run_id": "rt1"}, "T1b": {"run_id": "rt2"}}}
    p.write_text(yaml.safe_dump(b))
    for r in ("ra", "rb"):
        q = home / "stacks" / r / "env.json"
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(json.dumps(fake_env(r)))
    return str(p)


def test_d80_repost_stops_the_running_post_plan_after_its_unit_then_runs_the_new_one(tmp_path):
    e = FakeEngine(str(SPEC_LIVE), eng_fixture_bindings(tmp_path), log=lambda m: None)
    j = _to_running(e, "t0-r1")
    js = e.state["jobs"]["t0-r1"]
    main = js["conductor_run"]
    # an earlier post-plan (the 2 s rerun) is running
    js.update(post={"plan": "plans/m-core-q-d79.yaml", "run": main + "-tp", "after": main, "started": "x"},
              main_conductor_run=main, conductor_run=main + "-tp")
    running = json.dumps({"state": "measuring", "steps": []})
    e.remote = {"cat ~/runs/": "---\n%s\n---\nALIVE\n---\n" % running}
    e.state["signals"]["repost-t0-r1@d80"] = eng_mod.iso()
    e.step(j)
    assert js["repost"]["from_run"] == main + "-tp" and any("touch ~/runs/%s-tp/STOP" % main in c for c in e.ssh_log)
    e.step(j)
    assert js["repost"] and not js["repost"].get("stopped")     # its unit still runs: nothing else happens
    halted = json.dumps({"state": "halted", "halted": {"reason": "STOP file"}, "steps": []})
    e.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n---\n" % halted}
    e.step(j)
    assert js["repost"]["stopped"] and js["post"] is None and js["post_history"][0]["superseded"] == "D-80"
    assert any("SUPERSEDED.json" in c and "superseded (D-80)" in c for c in e.ssh_log)
    assert js["resumes"] == 0 and js["phase"] == "running" and "d80-go-t0-r1" in js["note"]
    e.state["signals"]["d80-go-t0-r1@x"] = eng_mod.iso()
    e.step(j)
    e.remote = {"code-": "CODE=ok code x", "cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % halted}
    e.step(j)
    assert js["post"]["plan"] == "plans/m-core-q-d80.yaml" and js["post"]["run"] == main + "-tp2"
    assert js["conductor_run"] == main + "-tp2" and "repost" not in js
    sh = (e.home / "stacks" / js["run"] / "run-t0-r1.sh").read_text()
    assert "--plan ../plans/m-core-q-d80.yaml --round-index 1 --reuse-load --results-from %s " % main in sh


def test_d80_repost_of_a_halted_post_plan(tmp_path):
    e = FakeEngine(str(SPEC_LIVE), eng_fixture_bindings(tmp_path), log=lambda m: None)
    j = _to_running(e, "t0-r1")
    js = e.state["jobs"]["t0-r1"]
    main = js["conductor_run"]
    js.update(post={"plan": "plans/m-core-q-d79.yaml", "run": main + "-tp", "after": main, "started": "x"},
              main_conductor_run=main, conductor_run=main + "-tp")
    e.set_phase("t0-r1", "halted", "second halt: 2 failed units")
    halted = json.dumps({"state": "halted", "halted": {"reason": "2 failed units"}, "steps": []})
    e.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n---\n" % halted}
    e.state["signals"]["repost-t0-r1@d80"] = eng_mod.iso()
    e.step(j)
    assert js["phase"] == "running" and js["repost"]
    e.step(j)
    assert js["post"] is None and js["post_history"][0]["run"] == main + "-tp" and js["phase"] == "running"


def test_d83_spec_frozen_settings_and_archive_without_prebuilt(tmp_path, eng):
    """A spec may carry loader settings frozen by another campaign (`frozen`); jobs name them in loader_from without a
    sweep job. The engine archive never copies the pre-built bulk bodies, and the cross-account staging copy is
    removed after the upload."""
    import re
    import tempfile
    from obench.campaign.spec import load_spec
    txt = SPEC_LIVE.read_text()
    d = Path(tempfile.mkdtemp(prefix="obench-spec-")) / "campaigns"
    d.mkdir()
    doc = yaml.safe_load(txt)
    doc["name"] = "full-x"
    doc["frozen"] = {"sweep": {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}, "evidence": "x"},
                     "sweep-pb": {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}, "evidence": "x"}}
    doc["jobs"] = [j for j in doc["jobs"] if j["id"] in ("t0-r1",)]
    for j in doc["jobs"]:
        j.pop("params", None)
        j["post_plan"] = None
    (d / "full-x.yaml").write_text(yaml.safe_dump(doc))
    sp = load_spec(str(d / "full-x.yaml"))
    assert sp.job("t0-r1").loader_from == ["sweep", "sweep-pb"]
    e = FakeEngine(str(d / "full-x.yaml"), eng._bp, log=lambda m: None)
    assert e.state["frozen"]["sweep-pb"]["inherited"] and e.frozen_for(sp.job("t0-r1"))["os"]["prebuilt"]
    from obench.campaign import status as S
    assert S.job_view(sp.job("t0-r1"), sp.doc)["deps"] == []
    js = {"run": "rc", "account": "b"}
    rec = e.start_archive(sp.job("t0-r1"), js, {})
    assert "--exclude '*/prebuilt/*'" in rec["cmd"] and re.search(r"&& rm -r \S+/mirror/rc$", rec["cmd"])
    rec = e.start_archive(sp.job("t0-r1"), dict(js, account="a"), {})
    assert "--exclude '*/prebuilt/*'" in rec["cmd"] and "rm -r" not in rec["cmd"]


def test_full_m_spec_loads():
    from obench.campaign.spec import load_spec
    sp = load_spec(str(ROOT / "campaigns" / "full-m-v1.yaml"))
    by = {j.id: j for j in sp.jobs}
    assert set(by) == {"t0-r1", "t0-r2", "t0-r3", "repro"} and all(j.post_plan == "plans/throughput.yaml"
                                                                    for j in sp.jobs)
    assert by["repro"].needs == ["t0-r1"] and sp.doc["frozen"]["sweep-pb"]["os"]["prebuilt"]
    assert len({j.stack for j in sp.jobs}) == 4


def test_full_s_spec_has_the_full_m_job_structure():
    """full-s-v1 runs the jobs of full-m-v1 (same ids, kinds, rounds, needs, post-plan kinds) on tier S."""
    from obench.campaign.spec import load_spec
    m = load_spec(str(ROOT / "campaigns" / "full-m-v1.yaml"))
    s = load_spec(str(ROOT / "campaigns" / "full-s-v1.yaml"))
    assert [(j.id, j.kind, j.round, j.needs) for j in s.jobs] == [(j.id, j.kind, j.round, j.needs) for j in m.jobs]
    assert all(j.plan == "plans/full-S.yaml" and j.post_plan == "plans/throughput-S.yaml" for j in s.jobs)
    assert s.doc["post_plan"]["kinds"] == m.doc["post_plan"]["kinds"]
    assert len({j.stack for j in s.jobs}) == 4 and s.doc["topology"] == "smoke" and s.doc["dataset"]["tier"] == "S"
    assert set(s.doc["dataset"]["tiers"]) == {"S", "XS"} and not any(j.loader_from for j in s.jobs)


def test_deploy_passes_the_specs_clickhouse_release(eng):
    """The spec's pins.ch_tag selects the ClickHouse release deployed; the stack guard then compares the same tag."""
    pins = eng.spec.doc.setdefault("pins", {})
    old = pins.get("ch_tag")
    try:
        pins["ch_tag"] = "v26.10.4.207-stable"
        cmd = eng.deploy_cmd("a", "r9", "/x/env.json")
        assert "--ch-version 26.10.4.207 --ch-channel stable " in cmd and cmd.index("--ch-version") < cmd.index("&&")
        pins["ch_tag"] = "latest"                    # not v<version>-<channel>: the env.py default applies
        assert "--ch-version" not in eng.deploy_cmd("a", "r9", "/x/env.json")
    finally:
        pins["ch_tag"] = old
