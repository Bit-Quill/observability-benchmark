# SPDX-License-Identifier: Apache-2.0
"""The merged campaign report the engine builds when a campaign of rounds has ended (obench.campaign.campreport)."""
import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport as cr
from test_campaign import FakeEngine
from test_campaign_add import code_tree

ROOT = Path(__file__).resolve().parents[2]
SPEC = Path(__file__).resolve().parent / "fixtures" / "campaigns" / "full-s-v1.yaml"
JOBS = {"t0-r1": "s1", "t0-r2": "s2", "t0-r3": "s3", "repro": "r"}


@pytest.fixture
def ceng(tmp_path):
    home = tmp_path / "home"
    src = code_tree(tmp_path / "src", "full-s-v1.yaml")
    b = {"campaign_id": "c", "home": str(home), "src": str(src), "key_dir": str(tmp_path / "keys"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "1", "profile": None, "bucket": "b1", "data_bucket": "d1", "subnet": "s1"}},
         "stacks": {s: {"run_id": "c" + s.lower(), "account": "a"} for s in ("S1", "S2", "S3", "R")}}
    bp = tmp_path / "b.yaml"
    bp.write_text(yaml.safe_dump(b))
    e = FakeEngine(str(SPEC), str(bp), log=lambda m: None)
    e._bp = str(bp)
    e.launched = []
    e.launch_report = lambda cmd, cwd, log: (e.launched.append((cmd, cwd)), os.getpid())[1]
    return e


def _end(eng, jid, phase="done", ended="2026-01-02T00:00:00Z", fault=0, apart=()):
    run = "c" + JOBS[jid]
    main = "%s-%s" % (run, jid)
    js = eng.state["jobs"][jid]
    js.update(phase=phase, run=run, account="a", ended=ended, main_conductor_run=main, conductor_run=main + "-tp",
              post={"run": main + "-tp", "plan": "plans/throughput-S.yaml", "after": main, "state": "archived"},
              main_conductor={"failed_units": list(apart), "not_counted": list(apart), "fault_count": fault},
              conductor={"failed_units": [], "not_counted": [], "fault_count": 0})
    return js


def _end_all(eng, **kw):
    for j in JOBS:
        _end(eng, j, **kw)


def test_engine_starts_the_report_when_every_job_has_ended(ceng):
    _end(ceng, "t0-r1")
    ceng.state["jobs"]["t0-r2"]["phase"] = "running"
    cr.poll(ceng)
    assert "campaign_report" not in ceng.state and not ceng.launched
    _end_all(ceng)
    assert ceng.finished() is False                       # due: the engine does not exit before it builds
    cr.poll(ceng)
    rp = ceng.state["campaign_report"]
    assert rp["state"] == "building" and rp["dir"] == "full-s-v1" and rp["why"] == "every job has ended"
    cmd, cwd = ceng.launched[0]
    assert cmd[:3] == ["nice", "-n", "10"] and cmd[-2:] == ["obench.campaign.campreport", rp["work"] + "/task.json"]
    assert cwd == str(ceng.src / "harness")               # the engine's own code tree
    task = json.loads(Path(rp["work"], "task.json").read_text())
    runs = task["runs"]
    assert [x["run"] for x in runs["rounds"]] == ["cs1-t0-r1", "cs2-t0-r2", "cs3-t0-r3"]
    assert [x["run"] for x in runs["posts"]] == ["cs1-t0-r1-tp", "cs2-t0-r2-tp", "cs3-t0-r3-tp"]
    assert runs["repro"]["run"] == "cr-repro" and runs["repro_post"]["run"] == "cr-repro-tp"
    assert runs["rounds"][0]["s3"] == "s3://d1/runs/cs1/conductor/cs1-t0-r1/"
    assert task["www_reports"] == str(ceng.home / "www" / "reports")
    assert [e["kind"] for e in ceng.state["events"]][-1] == "report_started"
    assert ceng.finished() is False                       # building
    cr.poll(ceng)
    assert len(ceng.launched) == 1                        # one build at a time


def test_ready_report_is_not_rebuilt_until_the_job_set_changes(ceng):
    _end_all(ceng)
    cr.poll(ceng)
    rp = ceng.state["campaign_report"]
    Path(rp["work"], "progress.json").write_text(json.dumps({"state": "ready", "ended": "2026-01-03T00:00:00Z",
                                                             "step": "installing", "sync": {"mode": "full"}}))
    cr.poll(ceng)
    assert rp["state"] == "ready" and ceng.state["events"][-1]["kind"] == "report_ready"
    assert ceng.finished() is True
    cr.poll(ceng)
    assert len(ceng.launched) == 1
    _end(ceng, "t0-r2", ended="2026-01-04T00:00:00Z")      # a rerun of round 2 finished later
    assert cr.due(ceng) == "the job set changed since the last build"
    cr.poll(ceng)
    rp = ceng.state["campaign_report"]
    assert len(ceng.launched) == 2 and rp["history"][-1]["state"] == "ready"
    Path(rp["work"], "progress.json").write_text(json.dumps({"state": "failed", "error": "RuntimeError: x"}))
    cr.poll(ceng)
    assert rp["state"] == "failed" and ceng.state["events"][-1]["level"] == "alert"
    cr.poll(ceng)
    assert len(ceng.launched) == 2                        # a failed build is not retried for the same job set
    assert ceng.finished() is True


def test_partial_name_for_a_halted_job_or_failed_units(ceng):
    _end_all(ceng, apart=["r1-TC-HOLD-01-ch"])            # a test result (D-77) is not a failed unit
    assert cr.report_dir(ceng, cr.plan_runs(ceng)) == "full-s-v1"
    _end(ceng, "t0-r3", fault=1)
    runs = cr.plan_runs(ceng)
    assert cr.report_dir(ceng, runs) == "full-s-v1-partial" and runs["partial"] == ["t0-r3: 1 failed unit(s)"]
    _end(ceng, "t0-r3")
    _end(ceng, "repro", phase="halted")
    assert cr.plan_runs(ceng)["partial"] == ["repro halted"]
    cr.poll(ceng)
    assert ceng.state["campaign_report"]["dir"] == "full-s-v1-partial"


def test_report_over_budget_is_stopped_and_alerts(ceng):
    _end_all(ceng)
    cr.poll(ceng)
    rp = ceng.state["campaign_report"]
    rp["started"] = "2026-01-01T00:00:00Z"
    rp["pid"] = 999999999                                   # not a live process: killpg is not reached
    cr.poll(ceng)
    assert rp["state"] == "failed" and ("budget" in rp["error"] or "exited" in rp["error"])
    ev = ceng.state["events"][-1]
    assert ev["kind"] == "report_failed" and ev["level"] == "alert"
    assert all(js["phase"] == "done" for js in ceng.state["jobs"].values())     # nothing else changes


def test_signal_rebuilds_and_force_builds_a_partial(ceng):
    _end(ceng, "t0-r1")
    ceng.state["signals"]["report@x"] = "2026-01-05T00:00:00Z"
    assert cr.due(ceng) is None                             # not every job has ended
    ceng.state["signals"]["report-force@y"] = "2026-01-05T00:00:01Z"
    cr.poll(ceng)
    rp = ceng.state["campaign_report"]
    assert rp["dir"] == "full-s-v1-partial" and "report-force@y" in rp["signals_done"]
    assert [x["run"] for x in json.loads(Path(rp["work"], "task.json").read_text())["runs"]["rounds"]] == [
        "cs1-t0-r1"]


def test_cli_signals_a_running_engine(ceng, tmp_path, capsys):
    from obench.campaign.cli import main
    ceng.save()
    assert main(["report", "--bindings", ceng._bp, "--tag", "t1"]) == 0
    assert (ceng.home / "signals" / "report@t1").exists()
    assert json.loads(capsys.readouterr().out)["signal"] == "report@t1"
    assert main(["report", "--bindings", ceng._bp, "--force", "--tag", "t2"]) == 0
    assert (ceng.home / "signals" / "report-force@t2").exists()


def test_cli_without_an_engine_finds_the_spec_and_refuses_while_jobs_run(ceng, capsys):
    from obench.campaign.cli import main
    ceng.save()
    old = time.time() - 2 * cr.ENGINE_FRESH_S
    os.utime(ceng.state_path, (old, old))                  # no engine has saved its state lately
    assert main(["report", "--bindings", ceng._bp, "--tag", "t3"]) == 2
    assert "not every job has ended" in capsys.readouterr().out
    st = json.loads(ceng.state_path.read_text())
    assert "report@t3" in st["campaign_report"]["signals_done"] and "state" not in st["campaign_report"]
    eng2 = FakeEngine(str(SPEC), ceng._bp, log=lambda m: None)
    _end_all(eng2)
    assert cr.due(eng2) == "every job has ended"           # the refused request is not acted on later


def _fake_harness(tmp_path):
    """A code tree whose `python -m obench.cli report` writes a report and records its arguments."""
    h = tmp_path / "harness"
    (h / "obench").mkdir(parents=True)
    (h / "obench" / "__init__.py").write_text("")
    (h / "obench" / "cli.py").write_text(
        "import json, os, sys\n"
        "a = sys.argv[1:]\n"
        "out = a[a.index('--out') + 1]\n"
        "os.makedirs(out)\n"
        "open(os.path.join(out, 'index.html'), 'w').write('<html>merged</html>')\n"
        "json.dump({'argv': a, 'seen': sorted(os.listdir(a[a.index('--campaign') + 1]))},"
        " open(os.path.join(out, 'campaign-report.json'), 'w'))\n")
    return h


def _task(tmp_path, runs):
    return {"work": str(tmp_path / "work"), "www_reports": str(tmp_path / "www" / "reports"), "dir": "camp",
            "name": "camp", "runs": runs, "python": sys.executable, "harness": str(_fake_harness(tmp_path)),
            "reserve_bytes": 100}


def _runs():
    def r(run, sr):
        return {"run": run, "stack_run": sr, "s3": "s3://d/runs/%s/conductor/%s/" % (sr, run), "profile": None}
    return {"rounds": [r("s1-t0-r1", "s1")], "posts": [r("s1-t0-r1-tp", "s1")], "val": [],
            "repro": r("r-repro", "r"), "repro_post": r("r-repro-tp", "r")}


OBJS = [("r1-TC-SER-01-ch/a1/requests.parquet", 50), ("r1-TC-SER-01-ch/a1/olproc/spec-1-1.json", 1000),
        ("r1-TC-SER-01-ch/a1/telemetry/ch_query_log_ip-1.parquet", 20),
        ("r1-TC-CON-01-ch/a1/telemetry/ch_query_log_ip-1.parquet", 500), ("state.json", 1)]


def _fake_s3(monkeypatch, free):
    synced = []
    monkeypatch.setattr(cr, "s3_list", lambda uri, profile=None: list(OBJS))

    def sync(uri, dest, filters, profile=None):
        synced.append((uri, dest, list(filters)))
        for k, _ in OBJS:
            if cr.selected(k, filters):
                p = Path(dest, k)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x")
    monkeypatch.setattr(cr, "s3_sync", sync)

    class U:
        def __init__(self, f):
            self.free = f
    monkeypatch.setattr(cr.shutil, "disk_usage", lambda p: U(free))
    return synced


def test_job_syncs_builds_installs_and_deletes_the_run_folders(tmp_path, monkeypatch):
    synced = _fake_s3(monkeypatch, 10 ** 12)
    old = tmp_path / "www" / "reports" / "camp"
    old.mkdir(parents=True)
    (old / "index.html").write_text("old")
    task = _task(tmp_path, _runs())
    Path(task["work"]).mkdir()
    Path(task["work"], "task.json").write_text(json.dumps(task))
    assert cr.main([str(Path(task["work"], "task.json"))]) == 0
    prog = json.loads(Path(task["work"], "progress.json").read_text())
    assert prog["state"] == "ready" and prog["sync"]["mode"] == "full" and len(synced) == 4
    assert (old / "index.html").read_text() == "<html>merged</html>"          # replaced in one rename
    rep = json.loads((old / "campaign-report.json").read_text())
    a = rep["argv"]
    w = task["work"] + "/runs/"
    assert a[:4] == ["report", "--campaign", w + "s1/conductor/s1-t0-r1", "--post"]
    assert a[a.index("--repro") + 1] == w + "r/conductor/r-repro"
    assert a[a.index("--repro-post") + 1] == w + "r/conductor/r-repro-tp"
    assert a[a.index("--name") + 1] == "camp" and "--val" not in a
    assert "--rerender-rounds" in a                     # D-262: the round pages follow the merged report's code
    assert all([tuple(x) for x in f] == list(cr.ALWAYS_EXCLUDE) for _, _, f in synced)   # full: every file
    assert not Path(task["work"], "runs").exists()                            # deleted; they stay in S3
    from types import SimpleNamespace
    from obench.mc.publish import Publisher
    p = SimpleNamespace(home=str(tmp_path), root_home=str(tmp_path), MERGED_DIR=Publisher.MERGED_DIR, report_rank=Publisher.report_rank,
                        campaign_ids=())                       # the publisher serves it as it is
    assert [x["dir"] for x in Publisher.merged_dirs(p, {"campaign": "camp"}, {"stacks": {}})] == ["camp"]


def test_short_disk_syncs_only_what_the_report_reads(tmp_path, monkeypatch):
    full = 4 * sum(b for _, b in OBJS)
    synced = _fake_s3(monkeypatch, full)                                      # short by the reserve
    task = _task(tmp_path, _runs())
    os.makedirs(task["work"])
    prog = cr.Progress(os.path.join(task["work"], "progress.json"))
    cr.run(task, prog)
    s = prog.doc["sync"]
    assert s["mode"] == "reads-only" and "short of" in s["why"] and s["reads_bytes"] == 4 * (50 + 20 + 1)
    assert all(("exclude", "*/olproc/*") in [tuple(x) for x in f] for _, _, f in synced)
    rep = json.loads((tmp_path / "www" / "reports" / "camp" / "campaign-report.json").read_text())
    assert "r1-TC-SER-01-ch" in rep["seen"]


def test_too_little_disk_fails_and_cleans_up(tmp_path, monkeypatch):
    _fake_s3(monkeypatch, 10)
    task = _task(tmp_path, _runs())
    os.makedirs(task["work"])
    Path(task["work"], "task.json").write_text(json.dumps(task))
    assert cr.main([str(Path(task["work"], "task.json"))]) == 1
    prog = json.loads(Path(task["work"], "progress.json").read_text())
    assert prog["state"] == "failed" and "short even of" in prog["error"]
    assert not (tmp_path / "www" / "reports" / "camp").exists() and not Path(task["work"], "runs").exists()


def test_reads_only_filters_keep_the_query_logs_the_readings_use():
    f = cr.ALWAYS_EXCLUDE + cr.READS_ONLY
    keep = ["r1-TC-SER-01-ch/a1/requests.parquet", "r1-TC-VAL-02-both/a1/telemetry/ch_query_log_ip-1-2-3-4.parquet",
            "r1-TC-CAL-01-ch/a2/telemetry/ch_query_log_ip-1.parquet", "r1-TC-SER-02-ch/a1/result.json", "state.json"]
    drop = ["r1-TC-SER-01-ch/a1/olproc/out-1-1.json.parquet", "r1-TC-CON-01-ch/a1/telemetry/ch_query_log_ip-1.parquet",
            "r1-TC-SER-01-ch/a1/telemetry/ch_metric_log_ip-1.parquet", "prebuilt/x.ndjson"]
    assert all(cr.selected(k, f) for k in keep) and not any(cr.selected(k, f) for k in drop)


def _two_tiers(ceng):
    """t0-r1/t0-r2 are tier S rounds, t0-r3 and repro tier M (D-117: one merged report per tier)."""
    for j in ceng.spec.jobs:
        j.params = {"tiers": ["S", "XS"] if j.id in ("t0-r1", "t0-r2") else ["M", "XS"]}


def test_each_tier_gets_its_own_report_as_soon_as_its_jobs_end(ceng):
    _two_tiers(ceng)
    assert cr.groups(ceng) == ["S", "M"]
    _end(ceng, "t0-r1")
    _end(ceng, "t0-r2")
    ceng.state["jobs"]["t0-r3"]["phase"] = "running"
    cr.poll(ceng)
    rp = ceng.state["campaign_reports"]["S"]
    assert rp["state"] == "building" and rp["dir"] == "full-s-v1-S" and rp["group"] == "S"
    assert rp["why"] == "every job of tier S has ended" and "campaign_report" not in ceng.state
    task = json.loads(Path(rp["work"], "task.json").read_text())
    assert [x["run"] for x in task["runs"]["rounds"]] == ["cs1-t0-r1", "cs2-t0-r2"] and task["name"] == "full-s-v1-S"
    assert task["runs"]["repro"] is None
    assert ceng.finished() is False
    rp["state"] = "ready"
    cr.poll(ceng)
    assert len(ceng.launched) == 1                        # tier M has not ended
    _end(ceng, "t0-r3")
    _end(ceng, "repro")
    cr.poll(ceng)
    m = ceng.state["campaign_reports"]["M"]
    assert m["dir"] == "full-s-v1-M" and m["state"] == "building" and len(ceng.launched) == 2
    task = json.loads(Path(m["work"], "task.json").read_text())
    assert [x["run"] for x in task["runs"]["rounds"]] == ["cs3-t0-r3"] and task["runs"]["repro"]["run"] == "cr-repro"


def test_one_tier_campaign_keeps_one_report(ceng):
    assert cr.groups(ceng) == [None]
    _end_all(ceng)
    cr.poll(ceng)
    assert ceng.state["campaign_report"]["dir"] == "full-s-v1" and "campaign_reports" not in ceng.state
