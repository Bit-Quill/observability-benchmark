# SPDX-License-Identifier: Apache-2.0
"""tools/run_status.py: one line per job of the engine's status file and one line per unit of a run folder, with a
STATE line and an exit code an operator script or a coding agent can act on."""
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "run_status.py"
spec = importlib.util.spec_from_file_location("run_status", TOOL)
RS = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RS)


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _status(phase="running", failed=(), age=30, alerts=()):
    return {"campaign": "smoke-v1", "checked": _iso(time.time() - age), "spend_usd": 1.5,
            "campaign_eta": {"eta_utc": "2030-01-01T10:00Z"}, "alerts": list(alerts),
            "jobs": [{"id": "smoke", "phase": phase, "units": 53, "units_done": 10, "failed_units": list(failed),
                      "current": "r1-TC-SER-01-os", "eta_utc": "2030-01-01T10:00Z", "note": "conductor running",
                      "last_error": None, "guard_problems": None}]}


def _run(tmp_path, args):
    return subprocess.run([sys.executable, str(TOOL)] + args, capture_output=True, text=True, timeout=60)


def test_campaign_states_and_exit_codes(tmp_path):
    f = tmp_path / "campaign-status.json"
    cases = [(_status(), "running", 0), (_status(phase="halted"), "attention", 1),
             (_status(failed=["r1-TC-SER-01-os"]), "attention", 1), (_status(age=3600), "attention", 1),
             (_status(phase="done", age=3600), "done", 3), (_status(phase="teardown_unverified"), "attention", 1)]
    for doc, state, rc in cases:
        f.write_text(json.dumps(doc))
        r = _run(tmp_path, ["campaign", str(f)])
        assert r.returncode == rc, (doc["jobs"][0]["phase"], r.stdout)
        assert r.stdout.strip().splitlines()[-1] == "STATE=" + state
        assert "job smoke %s units 10/53" % doc["jobs"][0]["phase"] in r.stdout


def test_campaign_unreadable_and_new_alert(tmp_path):
    r = _run(tmp_path, ["campaign", str(tmp_path / "missing.json")])
    assert r.returncode == 2 and "STATE=unreadable" in r.stdout
    doc = _status(alerts=[{"id": 7, "t": "x", "job": "smoke", "kind": "halt", "text": "halted"}])
    lines, state = RS.campaign_lines(doc, time.time(), seen_alert=7)
    assert state == "running"                    # an alert seen at the start is not new
    lines, state = RS.campaign_lines(doc, time.time(), seen_alert=6)
    assert state == "attention" and "new alert" in lines[-1]


def test_campaign_wait_returns_on_the_first_change(tmp_path):
    f = tmp_path / "campaign-status.json"
    f.write_text(json.dumps(_status(phase="halted")))
    t0 = time.time()
    r = _run(tmp_path, ["campaign", str(f), "--wait", "120", "--poll", "1"])
    assert r.returncode == 1 and time.time() - t0 < 30


def _unit(run, name, attempts, current=None, gates=None):
    d = run / name
    (d / ("a%d" % (current or len(attempts)))).mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"unit": name, "attempts": attempts,
                                                 "current": current or len(attempts)}))
    if gates is not None:
        (d / ("a%d" % (current or len(attempts))) / "gates.json").write_text(json.dumps(gates))


def test_run_lines_units_gates_and_states(tmp_path):
    runs = tmp_path / "runs"
    run = runs / "st1-smoke"
    run.mkdir(parents=True)
    (run / "state.json").write_text(json.dumps({"state": "measuring", "current": "r1-TC-SER-01", "failed_units": 0}))
    _unit(run, "r1-COMPAT-os", [{"status": "done", "result_status": "ok"}],
          gates=[{"gate": "G-01", "status": "pass"}, {"gate": "G-16", "status": "fail"}])
    _unit(run, "r1-TC-SER-01-os", [{"status": "failed", "result_status": "fail", "error": "boom",
                                    "superseded": {"reason": "x"}}, {"status": "done", "result_status": "ok"}])
    r = _run(tmp_path, ["run", str(run)])
    assert r.returncode == 0, r.stdout
    out = r.stdout.splitlines()
    assert out[0].startswith("run st1-smoke state measuring current r1-TC-SER-01")
    assert "G-16:fail" in next(x for x in out if x.startswith("r1-COMPAT-os"))
    assert "a2/2 done" in next(x for x in out if x.startswith("r1-TC-SER-01-os"))
    assert out[-1] == "STATE=running"
    _unit(run, "r1-TC-CON-01-ch", [{"status": "invalid", "result_status": "ok", "gates_failed": ["G-06"]}],
          gates=[{"gate": "G-06", "status": "fail"}])
    r = _run(tmp_path, ["run", str(run)])
    assert r.returncode == 1 and "r1-TC-CON-01-ch invalid" in r.stdout
    (run / "state.json").write_text(json.dumps({"state": "halted", "failed_units": 2,
                                                "halted": {"reason": "2 failed units", "step": "r1-TC-CON-01"}}))
    r = _run(tmp_path, ["run", "--newest", str(runs)])
    assert r.returncode == 1 and "halted: 2 failed units at r1-TC-CON-01" in r.stdout


def test_run_archived_is_done_and_aborted_copies_are_skipped(tmp_path):
    runs = tmp_path / "runs"
    for name, state in (("st1-smoke", "archived"), ("st1-smoke.aborted-1", "halted")):
        (runs / name).mkdir(parents=True)
        (runs / name / "state.json").write_text(json.dumps({"state": state, "failed_units": 0}))
    _unit(runs / "st1-smoke", "r1-COMPAT-ch", [{"status": "done", "result_status": "ok"}])
    time.sleep(0.01)
    (runs / "st1-smoke.aborted-1" / "state.json").touch()
    assert RS.newest_run(str(runs)).endswith("st1-smoke")
    r = _run(tmp_path, ["run", "--newest", str(runs)])
    assert r.returncode == 3 and r.stdout.splitlines()[-1] == "STATE=done"


def test_units_builds_the_ssh_call_from_the_engine_stack_folder(tmp_path, monkeypatch):
    sd = tmp_path / "stacks" / "st1"
    sd.mkdir(parents=True)
    (sd / "env.json").write_text(json.dumps({"clients": [{"public_ip": "192.0.2.10"}]}))
    calls = []
    monkeypatch.setattr(RS.subprocess, "run", lambda cmd, check: calls.append(cmd) or
                        type("R", (), {"returncode": 0})())
    assert RS.units_remote("st1", None, str(tmp_path)) == 0
    cmd = calls[0]
    assert cmd[cmd.index("-i") + 1] == str(tmp_path / "keys" / "obench-st1.pem")
    assert "UserKnownHostsFile=%s" % (sd / "known_hosts") in cmd and "ubuntu@192.0.2.10" in cmd
    assert cmd[-1] == "python3 obench/tools/run_status.py run --newest runs"
    RS.units_remote("st1", "st1-smoke-a2", str(tmp_path))
    assert calls[1][-1] == "python3 obench/tools/run_status.py run runs/st1-smoke-a2"


def test_help_runs_without_third_party_packages():
    r = subprocess.run([sys.executable, "-S", str(TOOL), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "campaign" in r.stdout
