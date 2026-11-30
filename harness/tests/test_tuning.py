# SPDX-License-Identifier: Apache-2.0
"""Tuning and sweeps: a tune job runs its trials and freezes the selection, a sweep freezes its setting and its result
follows the path its steps took, and a tune waits for a halted rehearsal."""
import json
from pathlib import Path

from obench import tuning
from obench.campaign import engine as eng_mod
from test_campaign import eng  # noqa: F401  (fixtures)


ROOT = Path(__file__).resolve().parents[2]


CANDS = ROOT / "plans" / "T1-candidates.yaml"


def cands():
    return tuning.load_candidates(str(CANDS))


# ------------------------------------------------------------------ metrics from a run directory
def _unit(rd, unit, status, result):
    d = rd / unit
    (d / "a1").mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [{"attempt": 1,
                                                                                          "status": status}]}))
    (d / "a1" / "result.json").write_text(json.dumps(result))


def _run_dir(tmp_path, name, p50, rows_s=1000.0, sto=100, scored=("Q1", "Q2", "Q3"), status="done"):
    rd = tmp_path / name
    _unit(rd, "r1-TC-VAL-01-both", "done", {"scored": list(scored)})
    for s in ("os", "ch"):
        _unit(rd, "r1-TC-ING-01-" + s, status, {"rows_per_s": rows_s})
        _unit(rd, "r1-TC-STO-01-" + s, "done", {"targets": {"logs": {"bytes": sto}, "spans": {"bytes": sto}}})
        _unit(rd, "r1-TC-SER-01-" + s, "done", {"queries": {q: {"summary": {"p50": v, "n": 20}, "errors": 0}
                                                            for q, v in p50.items()}})
    return str(rd)


BASE = {"p50": {"Q1": 10, "Q2": 20, "Q3": 40}}


# ------------------------------------------------------------------ the engine's tune job
def test_tune_job_runs_trials_and_freezes_selection(eng, tmp_path):  # noqa: F811
    c = cands()
    eng.state["jobs"]["rehearsal"]["phase"] = "done"
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    refused = c["systems"]["ch"][1]["id"]
    eng.remote = {"prep.done": "PREP=ok code abc",
                  "tune-preflight.json": json.dumps({refused: {"ok": False, "error": "Code: 36 bad index"},
                                                     c["systems"]["os"][1]["id"]: {"ok": True}})}
    eng.step(t)
    assert js["phase"] == "preparing"
    eng.step(t)
    assert js["phase"] == "preflight"
    eng.step(t)
    assert js["phase"] == "trials" and js["current_trial"]["conductor_run"] == "ra-tune-t0"
    upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x]
    assert '"os_procs": 144' in upd[-1] and '"tuning": {"os": {}, "ch": {}}' in upd[-1]
    assert '"round_targets": {"1": {"load": "tune"' in upd[-1]
    sh = (eng.home / "stacks" / "ra" / "run-tune-t0.sh").read_text()
    assert "plans/T1-trial.yaml" in sh and "--run-id ra-tune-t0" in sh
    eng.step(t)                                   # running (state file present, process alive)
    for k, kw in enumerate([BASE, {"p50": {"Q1": 8, "Q2": 16, "Q3": 32}}, BASE]):
        rd = _run_dir(tmp_path, "e%d" % k, **kw)
        met = json.dumps({s: tuning.metrics(rd, s) for s in ("os", "ch")})
        eng.remote = {"runs/ra-tune-t%d.done" % k: "EXIT=0\n---\n%s\n---\n" % json.dumps(
            {"state": "archived", "steps": []}), "tune-metrics-t%d.json" % k: met}
        eng.step(t)
        if k == 0:                                # slot 0 finished, slot 1 started
            upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x][-1]
            assert '"ch": {}' in upd and "severity.number" in upd            # refused CH slot runs the baseline
    assert js["phase"] == "archiving"
    sel = eng.state["tuned"]["tune"]
    assert sel["systems"]["os"]["layout"] == c["systems"]["os"][1]["id"]
    assert sel["systems"]["ch"]["layout"] is None                         # slot 1 ran the CH baseline
    assert (eng.home / "stacks" / "ra" / "record-tune-selection.json").exists()
    assert any(e["kind"] == "tuning_selected" for e in eng.state["events"])
    eng.step(t)
    eng.step(t)
    assert js["phase"] == "done" and eng.state["stacks"]["ra"].get("down")
    # a tuned round loads with the frozen selection and records it
    j = eng.spec.job("t1-r1")
    eng.cap = {"a": 300, "b": 300}
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(6):
        eng.step(j)
    assert eng.state["jobs"]["t1-r1"]["phase"] == "running"
    upd = [x for x in eng.ssh_log if "env-run.json" in x and "tuning" in x][-1]
    assert "severity.number" in upd
    rec = eng.state["jobs"]["t1-r1"]["record"]
    assert rec["tuning_selection"]["from"] == "tune" and rec["tuning"]["os"]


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
