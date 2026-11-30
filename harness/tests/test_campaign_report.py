# SPDX-License-Identifier: Apache-2.0
"""The campaign report: the merged report and campaign page of the engine's jobs, the report job that syncs, builds and
installs the run folders, its budget, and the CLI that builds a report without an engine."""
import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport as cr
from test_campaign import FakeEngine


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


ROOT = Path(__file__).resolve().parents[2]


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "campaigns"


def code_tree(path, *specs):
    """This checkout at `path` (links to its files) with the named fixture specs as its only campaigns."""
    path.mkdir()
    for p in ROOT.iterdir():
        if p.name not in ("campaigns", ".git"):
            (path / p.name).symlink_to(p, target_is_directory=p.is_dir())
    (path / "campaigns").mkdir()
    for s in specs:
        (path / "campaigns" / s).write_bytes((FIXTURES / s).read_bytes())
    return path
