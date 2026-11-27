# SPDX-License-Identifier: Apache-2.0
"""Engine rerun support (campaign.rerun): a round halted twice is recovered on its loaded data. The operator signal
`rerun-<job>@<tag>` starts reruns of the named units (refused while a client is busy), the job is `rerunning`, and
when every unit ends done the conductor is resumed with --resume and the job runs on: post-plan, a lease of the stack
by another campaign id (a secondary post-plan), archive and teardown. A rerun that does not pass sends the job back to
halted. Names and values are synthetic."""
import json
import subprocess

from obench.campaign import cli as ccli, registry, rerun as rr
from test_campaign import _to_running, eng  # noqa: F401  (fixture)


def _halt(eng, j, units_failed=2):
    st = json.dumps({"state": "halted", "halted": {"reason": "%d failed units" % units_failed}, "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j)                                  # a failed-units halt is not resumed: halted at once
    eng.step(j)                                  # a halted job stays halted until an operator signal
    return eng.state["jobs"][j.id]


def _signal(eng, job, units, reason="client fault in these units", tag="t1"):
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)
    (d / ("rerun-%s@%s" % (job, tag))).write_text(json.dumps({"units": units, "reason": reason}))
    eng.state["signals"]["rerun-%s@%s" % (job, tag)] = "2026-01-01T00:00:00Z"


def _probe(answers):
    def f(eng, env, run, units, n, idle=False):
        a = answers[0] if len(answers) == 1 else answers.pop(0)
        return json.loads(json.dumps(a))
    return f


UNITS = ["r1-TC-AA-01-os", "r1-TC-AA-01-ch"]
IDLE = {"cpu_a": 1.0, "cpu_b": 0.5, "busy": False, "done": None,
        "units": {u: {"attempt": 1, "status": "invalid"} for u in UNITS}}


def test_tonights_sequence_two_halts_reruns_resume_postplan_lease_archive_teardown(eng, monkeypatch, tmp_path):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    assert js["phase"] == "halted" and js["resumes"] == 0
    _signal(eng, "t0-r1", UNITS)
    running = {"done": None, "units": {u: {"attempt": 2, "status": "running", "started": "2026-01-01T00:01:00Z"}
                                       for u in UNITS}}
    passed = {"done": "%s rc=0\n%s rc=0\nEND\n" % tuple(UNITS),
              "units": {u: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                            "ended": "2026-01-01T00:20:00Z",
                            "history": [{"attempt": 1, "status": "invalid", "reason": "client fault"},
                                        {"attempt": 2, "status": "done"}]} for u in UNITS}}
    monkeypatch.setattr(rr, "_probe", _probe([IDLE, running, passed]))
    eng.step(j)
    assert js["phase"] == "rerunning" and [u["unit"] for u in js["rerun"]["units"]] == UNITS
    sh = (eng.home / "stacks" / js["run"] / "rerun-t0-r1-1.sh").read_text()
    assert all("obench.cli rerun %s %s" % (js["conductor_run"], u) in sh for u in UNITS) and "--reason" in sh
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["units"][0]["state"] == "running"
    eng.step(j)
    assert js["phase"] == "running" and js["resumes"] == 0 and js["rerun"]["resume"]["result"] == "yes"
    assert any("RESUME=--resume" in c for c in eng.ssh_log)
    assert js["attempt_history"][UNITS[0]][0]["status"] == "invalid"
    assert any(e["kind"] == "rerun_resumed" for e in eng.state["events"])
    # the round ends: post-plan, a lease (secondary post-plan), archive and teardown as designed
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)
    assert js["phase"] == "running" and js["post"]["run"].endswith("-tp")
    regp = tmp_path / "reg.json"
    regp.write_text(json.dumps({"campaigns": [], "leases": []}))
    eng.bind["registry"] = str(regp)
    from types import SimpleNamespace as NS
    other = NS(bind={"registry": str(regp)}, spec=NS(name="t-secondary"))
    registry.lease(other, js["run"], "a")
    eng.step(j)
    assert js["phase"] == "running" and not js["post"].get("ended")
    registry.unlease(other, js["run"])
    for _ in range(4):
        eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


def test_a_failing_rerun_sends_the_job_back_to_halted(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    _signal(eng, "t0-r1", UNITS[:1])
    failed = {"done": "%s rc=3\nEND\n" % UNITS[0],
              "units": {UNITS[0]: {"attempt": 2, "status": "invalid", "gates_failed": ["G-06"]}}}
    monkeypatch.setattr(rr, "_probe", _probe([IDLE, failed]))
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    eng.step(j)
    assert js["phase"] == "rerunning"
    eng.step(j)
    assert js["phase"] == "halted" and js["rerun"]["resume"]["result"] == "no" and "G-06" in js["rerun"]["resume"]["note"]
    assert sum("RESUME=--resume" in c for c in eng.ssh_log) == n0         # nothing resumed
    assert any(e["kind"] == "rerun_failed" and e["level"] == "alert" for e in eng.state["events"])


def test_a_rerun_while_a_client_is_busy_is_refused(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    _signal(eng, "t0-r1", UNITS, tag="busy")
    monkeypatch.setattr(rr, "_probe", _probe([dict(IDLE, busy=True)]))
    eng.step(j)
    assert js["phase"] == "halted" and "still running" in js["reruns_refused"][-1]["why"]
    _signal(eng, "t0-r1", UNITS, tag="cpu")
    monkeypatch.setattr(rr, "_probe", _probe([dict(IDLE, cpu_b=55.0)]))
    eng.step(j)
    assert js["phase"] == "halted" and "not idle" in js["reruns_refused"][-1]["why"]
    _signal(eng, "t0-r1", [], tag="empty")
    eng.step(j)
    assert "no units" in js["reruns_refused"][-1]["why"]
    assert sum(1 for e in eng.state["events"] if e["kind"] == "rerun_refused") == 3


def test_cli_writes_the_signal_with_units_and_reason(eng, capsys):
    rc = ccli.main(["rerun", "--bindings", eng._bp, "t0-r1", "r1-TC-AA-01-os,r1-TC-AA-01-ch", "--reason", "fault",
                    "--tag", "x1"])
    assert rc == 0
    body = json.loads((eng.home / "signals" / "rerun-t0-r1@x1").read_text())
    assert body == {"units": UNITS, "reason": "fault"}
    assert ccli.main(["rerun", "--bindings", eng._bp, "t0-r1", "not-a-unit", "--reason", "x"]) == 2


def _code_rerun(eng, monkeypatch, answers):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    h = eng.code_tarball()[1]
    js["code_hash"] = "0" * 64                   # the clients hold an older tree than the engine's src
    copied = []
    monkeypatch.setattr(eng, "scp_to", lambda env, local, remote, timeout=600: (
        copied.append(remote), subprocess.CompletedProcess([], 0, "", ""))[1])
    _signal(eng, "t0-r1", UNITS)
    monkeypatch.setattr(rr, "_probe", _probe(answers))
    eng.step(j)
    return j, js, h, copied


def test_a_rerun_installs_the_engines_code_tree_first_when_the_clients_hold_another(eng, monkeypatch):
    """A harness fix installed in the engine's src is rerun on the loaded data without a new attempt: the rerun
    script first installs the engine's tree on both clients (the code-only install of a post-plan), and once the
    reruns pass the job records the new tree as the clients' code."""
    passed = {"done": "%s rc=0\n%s rc=0\nEND\n" % tuple(UNITS),
              "units": {u: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                            "ended": "2026-01-01T00:20:00Z"} for u in UNITS}}
    j, js, h, copied = _code_rerun(eng, monkeypatch, [IDLE, passed])
    assert js["phase"] == "rerunning" and js["rerun"]["code"] == {"hash": h, "files": js["rerun"]["code"]["files"],
                                                                  "was": "0" * 64}
    assert "camp/code-%s.tgz" % h[:16] in copied and "camp/code-rerun-1.sh" in copied
    sh = (eng.home / "stacks" / js["run"] / "rerun-t0-r1-1.sh").read_text()
    assert sh.index("bash ~/camp/code-rerun-1.sh") < sh.index("cd ~/obench/harness") < sh.index("obench.cli rerun")
    code = (eng.home / "stacks" / js["run"] / "code-rerun-t0-r1-1.sh").read_text()
    assert "tree hash cli-a" in code and h in code and "code-%s.done" % h[:16] in code
    assert any("code %s installed on both clients first" % h[:12] in e["text"] for e in eng.state["events"]
               if e["kind"] == "rerun_started")
    eng.step(j)
    assert js["phase"] == "running" and js["code_hash"] == h


def test_a_failed_code_install_halts_the_rerun_before_any_unit(eng, monkeypatch):
    failed = {"done": "CODE=fail CODE=fail tree hash cli-b abc != def\nEND\n",
              "units": {u: {"attempt": 1, "status": "invalid"} for u in UNITS}}
    j, js, h, _ = _code_rerun(eng, monkeypatch, [IDLE, failed])
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    eng.step(j)
    assert js["phase"] == "halted" and "code install failed" in js["history"][-1]["note"]
    assert js["code_hash"] == "0" * 64 and sum("RESUME=--resume" in c for c in eng.ssh_log) == n0


def test_a_rerun_keeps_the_clients_code_when_it_is_current_or_refresh_is_off(eng, monkeypatch):
    j, js, h, copied = _code_rerun(eng, monkeypatch, [IDLE])
    assert copied                                   # differs: installed
    js.pop("rerun")
    js["phase"] = "halted"
    eng.bind["rerun_refresh_code"] = False
    copied.clear()
    _signal(eng, "t0-r1", UNITS, tag="t2")
    eng.step(j)
    sh = (eng.home / "stacks" / js["run"] / "rerun-t0-r1-2.sh").read_text()
    assert "code-rerun" not in sh and copied == ["camp/rerun-2.sh"]


def test_a_done_job_with_a_failed_unit_is_rerun_and_resumed(eng, monkeypatch):
    """D-362: a job that ended done with one failed unit (under the halt threshold) is recovered like a halted one:
    the rerun starts, and when it passes the conductor is resumed and the job runs on to its end; a done job with no
    failed unit is refused."""
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    js["phase"] = "done"
    js["conductor"] = dict(js.get("conductor") or {}, fault_count=0, failed_units=[])
    _signal(eng, "t0-r1", UNITS[:1], tag="none")
    monkeypatch.setattr(rr, "_probe", _probe([IDLE]))
    eng.step(j)
    assert js["phase"] == "done" and "no failed unit" in js["reruns_refused"][-1]["why"]
    js["conductor"] = dict(js["conductor"], fault_count=1, failed_units=[UNITS[0]])
    _signal(eng, "t0-r1", UNITS[:1], tag="one")
    passed = {"done": "%s rc=0\nEND\n" % UNITS[0],
              "units": {UNITS[0]: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                                   "ended": "2026-01-01T00:03:00Z"}}}
    monkeypatch.setattr(rr, "_probe", _probe([IDLE, passed]))
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["from_phase"] == "done"
    eng.step(j)
    assert js["phase"] == "running" and js["rerun"]["resume"]["result"] == "yes"
    assert sum("RESUME=--resume" in c for c in eng.ssh_log) == n0 + 1


def test_remeasure_reruns_storage_on_a_done_job_with_no_failed_unit(eng, monkeypatch):
    """D-373: `--remeasure` (signal body `remeasure: true`) reruns TC-STO-01 units of a job that ended done with no
    failed unit, then resumes it; any other unit, or no remeasure flag, is refused as before (D-362)."""
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    js["phase"] = "done"
    js["conductor"] = dict(js.get("conductor") or {}, fault_count=0, failed_units=[])
    sto = ["r1-TC-STO-01-os"]
    d = eng.home / "signals"
    d.mkdir(parents=True, exist_ok=True)

    def sig(tag, body):
        (d / ("rerun-t0-r1@%s" % tag)).write_text(json.dumps(body))
        eng.state["signals"]["rerun-t0-r1@%s" % tag] = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(rr, "_probe", _probe([IDLE]))
    sig("plain", {"units": sto, "reason": "merges finished"})
    eng.step(j)
    assert js["phase"] == "done" and "--remeasure" in js["reruns_refused"][-1]["why"]
    sig("other", {"units": UNITS[:1], "reason": "x", "remeasure": True})
    eng.step(j)
    assert js["phase"] == "done" and "no failed unit" in js["reruns_refused"][-1]["why"]
    passed = {"done": "%s rc=0\nEND\n" % sto[0],
              "units": {sto[0]: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                                 "ended": "2026-01-01T00:03:00Z"}}}
    idle = dict(IDLE, units={sto[0]: {"attempt": 1, "status": "done"}})
    monkeypatch.setattr(rr, "_probe", _probe([idle, passed]))
    sig("sto", {"units": sto, "reason": "measured before the merges finished", "remeasure": True})
    eng.step(j)
    assert js["phase"] == "rerunning" and js["rerun"]["from_phase"] == "done"
    eng.step(j)
    assert js["phase"] == "running" and js["rerun"]["resume"]["result"] == "yes"


def test_remeasure_cli_takes_storage_units_only(tmp_path):
    import yaml
    from obench.campaign import cli as ccli
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(tmp_path / "home"), "accounts": {}, "stacks": {}, "ssh_cidrs": [],
                                 "key_dir": str(tmp_path / "keys")}))
    assert ccli.main(["rerun", "--bindings", str(b), "j1", "r1-TC-AA-01-os", "--reason", "x", "--remeasure"]) == 2
    assert ccli.main(["rerun", "--bindings", str(b), "j1", "r1-TC-STO-01-os", "--reason", "x", "--remeasure",
                      "--tag", "t"]) == 0
    body = json.loads((tmp_path / "home" / "signals" / "rerun-j1@t").read_text())
    assert body == {"units": ["r1-TC-STO-01-os"], "reason": "x", "remeasure": True}
