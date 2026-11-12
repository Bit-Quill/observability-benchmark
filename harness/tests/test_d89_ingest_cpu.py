# SPDX-License-Identifier: Apache-2.0
"""D-89: G-06 on a unit with a concurrent ingest stream judges the query driver's CPU (the client host's CPU minus the
ingest senders' measured CPU on the same client) and its lag; a client host at 95% CPU or more still fails; the
senders log their CPU over time. The offline re-derivation (obench.rederive_g06) applies D-85, D-87 and D-89 to the
saved records of a unit whose G-06 failed, keeps every other gate and the H-30 verdicts, and never writes into a run
folder. All values are synthetic."""
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import gates, rederive_g06
from obench.backends.base import Result
from obench.rundir import Requests, write_json

T0 = 1_800_000_000.0


def _unit(ad, host_pct, sender_cpu_s, vcpus=32, levels=("50",), with_log=False, client="cli-a", seconds=600.0):
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    rq = Requests()
    lv = {}
    for k, name in enumerate(levels):
        t0 = T0 + k * 1000
        steps = [{"step": "L%s-10%%" % name, "t0_wall": t0 + 60, "t1_wall": t0 + seconds, "lag_p99_ms": 0.4}]
        ing = {"cpu_s": sender_cpu_s, "seconds": seconds, "host_cpus": vcpus if with_log else None,
               "t0": t0, "t1": t0 + seconds}
        if with_log:
            ing["cpu_log"] = [[t0 + 10 * i, sender_cpu_s * i * 10 / seconds] for i in range(int(seconds / 10) + 1)]
        lv[name] = {"steps": steps, "ingest": ing}
        for i in range(100):
            t = int((t0 + 100 + i) * 1e9)
            rq.add(Result(status="ok", t_start_ns=t + 300_000, t_end_ns=t + 50_000_000, columns=[], rows=None, n_rows=0,
                          n_bytes=0), qid="S1", query_id="q%s-%d" % (name, i), purpose="sweep",
                   step="L%s-10%%" % name, t_sched_ns=t)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"levels": lv, "lateness_limit_ms": 5.0, "status": "ok",
                                                 "step_order": ["L%s-10%%" % n for n in levels],
                                                 "reading": {"best": None}})
    rows = [{"t": T0 + k * 1000 + i, "cpu_pct": host_pct} for k in range(len(levels)) for i in range(0, int(seconds), 2)]
    pq.write_table(pa.Table.from_pylist(rows), os.path.join(ad, "telemetry", "client-%s.parquet" % client))
    run = os.path.dirname(os.path.dirname(ad))
    write_json(os.path.join(run, "env.redacted.json"), {"clients": [{"name": "cli-a", "instance_type": "c7g.8xlarge"},
                                                                    {"name": "cli-b", "instance_type": "c7g.8xlarge"}]})
    man = {"type": "sweep_ingest", "client": client}
    write_json(os.path.join(ad, "manifest.json"), man)
    return man


def _g06(ad, man):
    return gates.g06(ad, man, None)


def test_driver_cpu_is_the_host_cpu_minus_the_senders(tmp_path):
    ad = str(tmp_path / "run" / "r1-TC-CON-05-ch" / "a1")
    # host 80%; senders 0.6 x 32 vCPU for 600 s = 60% of the host: the query driver used about 20%
    man = _unit(ad, host_pct=80.0, sender_cpu_s=0.6 * 32 * 600)
    g = _g06(ad, man)
    assert g["status"] == "pass", g
    v = g["values"]
    assert abs(v["client_cpu_p95"] - 20.0) < 0.5 and v["host_cpu_p95"] == {"cli-a": 80.0}
    assert v["loader_cpu_pct"] == {"50": 60.0} and v["cpu_judged"].startswith("query driver")
    assert v["loader_source"] == "senders' CPU seconds per level"


def test_a_host_at_95_percent_fails_even_when_the_senders_used_most_of_it(tmp_path):
    ad = str(tmp_path / "run" / "r1-TC-CON-05-ch" / "a1")
    man = _unit(ad, host_pct=96.0, sender_cpu_s=0.9 * 32 * 600)
    g = _g06(ad, man)
    assert g["status"] == "fail" and "host CPU p95" in g["detail"]


def test_the_driver_itself_over_70_percent_still_fails(tmp_path):
    ad = str(tmp_path / "run" / "r1-TC-CON-05-ch" / "a1")
    man = _unit(ad, host_pct=90.0, sender_cpu_s=0.1 * 32 * 600)
    assert _g06(ad, man)["status"] == "fail"


def test_the_senders_cpu_log_is_used_sample_by_sample(tmp_path):
    ad = str(tmp_path / "run" / "r1-TC-CON-05-ch" / "a1")
    man = _unit(ad, host_pct=80.0, sender_cpu_s=0.6 * 32 * 600, with_log=True)
    g = _g06(ad, man)
    assert g["status"] == "pass" and g["values"]["loader_source"] == "senders' CPU log"
    assert abs(g["values"]["client_cpu_p95"] - 20.0) < 0.5


def test_unknown_client_size_keeps_the_host_cpu(tmp_path):
    ad = str(tmp_path / "run" / "r1-TC-CON-05-ch" / "a1")
    man = _unit(ad, host_pct=80.0, sender_cpu_s=0.6 * 32 * 600)
    os.remove(str(tmp_path / "run" / "env.redacted.json"))
    g = _g06(ad, man)
    assert g["status"] == "fail" and "cpu_judged" not in g["values"]


def _attempts(unit_dir, atts):
    write_json(os.path.join(unit_dir, "manifest.json"), {"unit": os.path.basename(unit_dir), "current": atts[-1]["attempt"],
                                                         "attempts": atts})


def test_offline_rederivation_keeps_other_gates_and_writes_nothing_in_the_run(tmp_path):
    run = tmp_path / "run"
    u = run / "r1-TC-CON-05-ch"
    man = _unit(str(u / "a1"), host_pct=80.0, sender_cpu_s=0.6 * 32 * 600)
    write_json(str(u / "a1" / "gates.json"), [{"gate": "G-06", "status": "fail", "blocking": True,
                                               "detail": "client CPU p95 80.0", "values": {"client_cpu_p95": 80.0}}])
    _attempts(str(u), [{"attempt": 1, "status": "invalid", "gates_failed": ["G-06"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    before = sorted((p, os.path.getmtime(os.path.join(p, f))) for p, _d, fs in os.walk(run) for f in fs)
    ov = rederive_g06.rederive([str(run)])
    rec = ov["units"]["run/r1-TC-CON-05-ch"]
    assert rec["engine_status"] == "invalid" and rec["status"] == "done" and rec["rules"] == ["D-89"]
    assert rec["tag"] == "re-derived (D-89)" and rec["engine_g06"]["client_cpu_p95"] == 80.0
    assert ov["changed"] == ["run/r1-TC-CON-05-ch"]
    assert sorted((p, os.path.getmtime(os.path.join(p, f))) for p, _d, fs in os.walk(run) for f in fs) == before
    # another blocking gate keeps the unit invalid
    _attempts(str(u), [{"attempt": 1, "status": "invalid", "gates_failed": ["G-06", "G-07"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    assert rederive_g06.rederive([str(run)])["units"]["run/r1-TC-CON-05-ch"]["status"] == "invalid"
    # a D-77 failure stays unless the H-30 base overlay re-derived it
    _attempts(str(u), [{"attempt": 1, "status": "failed", "gates_failed": ["G-06"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    r = json.load(open(str(u / "a1" / "result.json")))
    r["d77"] = {"failed": True, "reasons": ["level 50: not saturated"]}
    write_json(str(u / "a1" / "result.json"), r)
    assert rederive_g06.rederive([str(run)])["units"]["run/r1-TC-CON-05-ch"]["status"] == "failed"
    base = {"built": "t", "units": {"run/r1-TC-CON-05-ch": {"run": "run", "unit": "r1-TC-CON-05-ch", "d77": [],
                                                             "status": "invalid", "engine_status": "failed",
                                                             "changed": True}}}
    rec = rederive_g06.rederive([str(run)], base=base)["units"]["run/r1-TC-CON-05-ch"]
    assert rec["status"] == "done" and rec["rules"] == ["H-30", "D-89"] and rec["tag"] == "re-derived (H-30, D-89)"
    base["units"]["run/r1-TC-CON-05-ch"]["changed"] = False        # H-30 did not change it: only D-89 is named
    base["units"]["run/r1-TC-CON-05-ch"]["d77"] = []
    rec = rederive_g06.rederive([str(run)], base=base)["units"]["run/r1-TC-CON-05-ch"]
    assert rec["rules"] == ["D-89"]


def test_mission_control_reads_the_combined_overlay_with_its_rule_label(tmp_path):
    from obench.mc.publish import Publisher
    p = Publisher.__new__(Publisher)
    p.entry, p.root_home, p.state_path = {"id": "c1"}, str(tmp_path), tmp_path / "state.json"
    (tmp_path / "overlays" / "h30").mkdir(parents=True)
    (tmp_path / "overlays" / "h30" / "c1.json").write_text(json.dumps({"units": {"r/u1": {
        "run": "r", "unit": "u1", "status": "done", "engine_status": "failed", "changed": True}}}))
    assert p.overlay_path().parent.name == "h30" and p.rederived("r", "u1")["label_tag"] == "re-derived (H-30)"
    (tmp_path / "overlays" / "g06").mkdir(parents=True)
    (tmp_path / "overlays" / "g06" / "c1.json").write_text(json.dumps({"units": {"r/u2": {
        "run": "r", "unit": "u2", "status": "done", "engine_status": "invalid", "changed": True, "rules": ["D-87"],
        "tag": "re-derived (D-87)", "g06": {"status": "warn"}}}}))
    p._ov = ({}, None)
    rd = p.rederived("r", "u2")
    assert p.overlay_path().parent.name == "g06" and rd["label_tag"] == "re-derived (D-87)" and rd["rules"] == ["D-87"]
