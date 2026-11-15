# SPDX-License-Identifier: Apache-2.0
"""G-07 rejections above the knee, G-08 restart detail, the cold-cycle contract and the host bootstrap's upgrade policy."""
import json
import os
import re
from types import SimpleNamespace

from obench import cold, gates
from obench.backends.base import Result
from obench.catalog import REPO_ROOT
from obench.drivers import serial
from obench.rundir import Requests, write_json


def _res(status="ok"):
    return Result(status=status, t_start_ns=1_000_000, t_end_ns=2_000_000, columns=[], rows=None, n_rows=0, n_bytes=0)


def _sweep(ad, rejected_in):
    rq = Requests()
    for step in ("s1", "s2", "s3"):
        for i in range(200):
            st = "rejected" if step in rejected_in and i < 50 else "ok"
            rq.add(_res(st), qid="Q7", query_id="%s-%d" % (step, i), purpose="sweep", step=step, t_sched_ns=1_000_000)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"step_order": ["s1", "s2", "s3"], "reading": {"best": {"step": "s2"}}})
    return {x["gate"]: x for x in gates.evaluate(ad, {"type": "sweep"})}["G-07"]


def test_g07_rejections_above_the_knee_are_counted_not_warned(tmp_path):
    r = _sweep(str(tmp_path), {"s3"})
    assert r["status"] == "pass" and r["values"] == {"rejected": 50, "rejected_scored": 0}
    assert "50 rejected" in r["detail"]


def test_g07_rejections_in_a_scored_step_warn(tmp_path):
    r = _sweep(str(tmp_path), {"s2"})
    assert r["status"] == "warn" and r["values"]["rejected_scored"] == 50


def test_g08_names_the_restarted_host(tmp_path):
    ad = str(tmp_path)
    write_json(os.path.join(ad, "g08-before.json"), {"start_times": {"h1": 1000, "h2": 1000, "h3": 1000}})
    write_json(os.path.join(ad, "g08-after.json"), {"start_times": {"h1": 1001, "h2": 9000, "h3": 1000}})
    r = {x["gate"]: x for x in gates.evaluate(ad, {"type": "dashboard"})}["G-08"]
    assert r["status"] == "fail" and r["detail"] == "process start times changed: h2"
    assert r["changed"] == {"h2": {"before": 1000, "after": 9000}}


def test_cold_contract_ch():
    before = {"ch-1": {"uptime_s": 9000, "os_memory_cached": 5e9}, "ch-2": {"uptime_s": 9000, "os_memory_cached": 5e9}}
    after = {"ch-1": {"uptime_s": 30, "os_memory_cached": 1e8}, "ch-2": {"uptime_s": 31, "os_memory_cached": 2e8}}
    r = cold.contract({"system": "ch", "before": before, "after": after, "g16_pass": True})
    assert r["uptime_reset"] is True and r["cache_dropped"] is True and r["g16_pass"] is True
    r = cold.contract({"system": "ch", "before": before, "after": {"ch-1": after["ch-1"]}})   # ch-2 never came back
    assert r["uptime_reset"] is False and r["cache_dropped"] is False


def test_cold_contract_os():
    r = cold.contract({"system": "os", "data_nodes": 2, "restarted": {"a": True, "b": True}})
    assert r["uptime_reset"] is True and r["cache_dropped"] is None
    assert cold.contract({"system": "os", "data_nodes": 2, "restarted": {"a": True, "b": False}})["uptime_reset"] is False
    assert cold.contract({"system": "os", "data_nodes": 3, "restarted": {"a": True, "b": True}})["uptime_reset"] is False


def test_cold_skip_reason_carries_a_pre_recorded_gate_detail(tmp_path):
    p = tmp_path / "r1-COMPAT-ch" / "a1" / "compat" / "g16-cold.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"status": "fail", "pre_recorded": True, "detail": "no cold test on this build"}))
    run = SimpleNamespace(attempts=lambda unit: [{"attempt": 1}] if unit == "r1-COMPAT-ch" else [],
                          p=lambda *parts: str(tmp_path.joinpath(*parts)))
    ctx = SimpleNamespace(plan=SimpleNamespace(tests=[SimpleNamespace(type="compat", params={})]), round=1,
                          system="ch", run=run, env={})
    ok, why = serial._gate_passed(ctx, "G-16")
    assert not ok and why == "G-16 in r1-COMPAT-ch: fail (recorded before the run: no cold test on this build)"


def test_bootstrap_turns_off_automatic_upgrades_before_the_package_step():
    s = open(os.path.join(REPO_ROOT, "infra", "deploy", "host", "bootstrap.sh")).read()
    off, pkg = s.index("STEP=no-auto-upgrades"), s.index("STEP=packages")
    assert off < pkg
    block = s[off:pkg]
    assert re.search(r"systemctl disable --now apt-daily\.timer apt-daily-upgrade\.timer", block)
    assert "unattended-upgrades.service" in block and "APT::Periodic::Unattended-Upgrade \"0\"" in block
    assert "$nrconf{restart} = 'l';" in block
