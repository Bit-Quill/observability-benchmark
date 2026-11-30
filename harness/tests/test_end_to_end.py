# SPDX-License-Identifier: Apache-2.0
"""End-to-end checks on the shared fake runs of conftest.py: a W1 run (conductor, drivers, gates, round report, a
rerun, the live page and the watcher), a W2 run, the merged campaign report of two W1 runs, and the scoring rules of
the round report on changed copies of the W1 run."""
import json
import os
import shutil
import statistics
from html import escape

import pytest

from obench import catalog, cli, conductor, watch
from obench.report.build import build
from obench.report.campaign import W2_NOTE, build_campaign, run_summary
from obench.report.html import fmt
from obench.rundir import RunDir


def _read(path):
    return json.loads(path.read_text())


def _write(path, doc):
    path.write_text(json.dumps(doc))


def _attempt(run, unit):
    return RunDir(str(run.parent), run.name).attempt_dir(unit)


def _result(run, unit, name="result.json"):
    return json.loads(open("%s/%s" % (_attempt(run, unit), name)).read())


# ------------------------------------------------------------------ W1 run


def test_a_w1_run_runs_every_unit_and_keeps_its_records(w1_run):
    rd = RunDir(str(w1_run.parent), w1_run.name)
    st = rd.state()
    assert st["state"] == "reported", st.get("halted")
    bad = [(s["key"], s["status"], s.get("units_result")) for s in st["steps"] if s["status"] != "done"]
    assert not bad, bad
    assert {s["test"] for s in st["steps"]} >= {"COMPAT", "TC-ING-01", "TC-VAL-01", "TC-SER-01", "TC-CON-01",
                                               "TC-MIX-01", "TC-DSH-01", "TC-ALR-01", "TC-WIN-01"}
    for u in rd.units():
        ad = rd.attempt_dir(u)
        for f in ("manifest.json", "result.json", "gates.json", "requests.parquet"):
            assert os.path.exists(os.path.join(ad, f)), (u, f)
    assert (w1_run / "versions.lock.json").exists() and (w1_run / "events.jsonl").exists()


def test_the_w1_units_record_answers_timings_sweeps_and_loads(w1_run):
    val = _result(w1_run, "r1-TC-VAL-01-both", "validation.json")
    outs = {p["outcome"] for p in val["summary"].values()}
    assert outs <= {"match", "approx"}, [(q, p["outcome"], p["reasons"]) for q, p in val["summary"].items()
                                         if p["outcome"] not in ("match", "approx")]
    scored = [q for q, p in val["summary"].items() if p["scored"]]
    assert len(scored) >= 40
    ser = _result(w1_run, "r1-TC-SER-01-os")
    assert set(scored) <= set(ser["queries"]) and all(len(ser["queries"][q]["hot"]) >= 2 for q in scored)
    sw = _result(w1_run, "r1-TC-CON-01-cs")
    assert sw["reading"]["max_rate_at_slo"] > 0 and sw["steps"]
    assert all(x.get("inflight_cap_required") is not None and "drain_s" in x for x in sw["steps"])
    ing = _result(w1_run, "r1-TC-ING-01-os", "load-check.json")
    assert set(ing["targets"]) == {"logs", "spans"} and all(c["equal"] for c in ing["targets"].values())
    frs = _result(w1_run, "r1-TC-FRS-01-cs")
    assert frs["visible"] == frs["markers"] > 0
    gates = {g["gate"]: g["status"] for g in json.loads(open(_attempt(w1_run, "r1-TC-SER-01-os") + "/gates.json")
                                                        .read())}
    assert all(gates[g] == "pass" for g in ("G-01", "G-04", "G-07", "G-10", "G-14"))


def test_the_round_report_has_every_section(w1_run):
    rep = w1_run / "report"
    rj = _read(rep / "report.json")
    assert rj["overall"]["n"] >= 40 and rj["sweeps"]["TC-CON-01"]["os"] and rj["sweeps"]["TC-CON-01"]["ch"]
    html = (rep / "index.html").read_text()
    for a in ('id="summary"', 'id="queries"', 'id="sweeps"', 'id="ingest"', 'id="answers"', 'id="validity"',
              'id="method"', 'id="q-Q7"', 'id="t-TC-CON-01"', 'id="t-TC-ING-01"', "<svg", "QUICK MODE"):
        assert a in html, a
    assert "max rate at SLO" in (rep / "summary.md").read_text()


def test_a_rerun_keeps_the_earlier_attempts(w1_run, tmp_path, monkeypatch):
    """A rerun adds an attempt and keeps the earlier ones; --reason labels the earlier attempts superseded (D-79),
    and the round report lists the rerun."""
    monkeypatch.setenv("OBENCH_BOOT", "200")
    runs = tmp_path / "runs"
    shutil.copytree(w1_run, runs / "w1")
    r = conductor.rerun(str(runs), "w1", "r1-TC-SER-01-cs")
    assert r["status"] == "done"
    rd = RunDir(str(runs), "w1")
    assert [a["attempt"] for a in rd.attempts("r1-TC-SER-01-cs")] == [1, 2]
    assert os.path.isdir(rd.p("r1-TC-SER-01-cs", "a1")) and os.path.isdir(rd.p("r1-TC-SER-01-cs", "a2"))
    html = open(rd.p("report", "index.html")).read()
    assert "r1-TC-SER-01-c" in html.split('id="reruns"')[1]     # ClickStack is listed under the ClickHouse key
    assert cli.main(["rerun", "w1", "r1-TC-STO-01-os", "--runs", str(runs), "--reason", "D-79 knee search"]) == 0
    at = rd.attempts("r1-TC-STO-01-os")
    assert [a["attempt"] for a in at] == [1, 2] and at[0]["superseded"]["label"] == "superseded"
    assert "superseded" not in at[1] and os.path.isdir(rd.p("r1-TC-STO-01-os", "a1"))


def test_the_live_page_and_the_watcher_read_a_run(w1_run, tmp_path):
    runs = tmp_path / "runs"
    shutil.copytree(w1_run, runs / "w1")
    assert cli.main(["live", "w1", "--runs", str(runs)]) == 0
    assert "Serial progress" in (runs / "w1" / "live" / "index.html").read_text()
    assert watch.main(str(runs / "w1"), once=True) == 0
    assert _read(runs / "w1" / "watch-status.json")["code"] == 0
    assert watch.main(str(runs / "missing"), once=True) == 4


# ------------------------------------------------------------------ scoring rules of the round report


def _report(run):
    build(str(run))
    rep = run / "report"
    return _read(rep / "report.json"), (rep / "summary.md").read_text(), (rep / "index.html").read_text()


def _set_status(run, unit, status):
    p = run / unit / "manifest.json"
    um = _read(p)
    um["attempts"][-1]["status"] = status
    _write(p, um)


def _add_serial_round_2(run, os_scale):
    """Round 2 of TC-SER-01 as a copy of round 1, its OS-OPT hot samples scaled, so a median shows which rounds
    entered it."""
    for s in ("os", "cs"):
        shutil.copytree(run / ("r1-TC-SER-01-" + s), run / ("r2-TC-SER-01-" + s))
        man = _read(run / ("r2-TC-SER-01-" + s) / "a1" / "manifest.json")
        man["round"] = 2
        _write(run / ("r2-TC-SER-01-" + s) / "a1" / "manifest.json", man)
    res_p = run / "r2-TC-SER-01-os" / "a1" / "result.json"
    res = _read(res_p)
    for v in res["queries"].values():
        v["hot"] = [x * os_scale for x in v["hot"]]
    _write(res_p, res)
    return res


def test_units_that_are_not_scored_stay_out_of_the_scores(w1_run, copy_run, monkeypatch):
    """Only units that ended as done and fail no blocking gate are scored: the suite ratios, the summary's rates,
    report.json and the campaign's ingest rates leave out invalid, failed (D-77) and skipped units."""
    monkeypatch.setenv("OBENCH_BOOT", "200")
    base_rate = _read(w1_run / "r1-TC-CON-01-cs" / "a1" / "result.json")["reading"]["max_rate_at_slo"]
    run = copy_run(w1_run)
    r2_os = _add_serial_round_2(run, os_scale=2.0)
    _set_status(run, "r1-TC-SER-01-os", "invalid")       # e.g. a blocking gate failed
    _set_status(run, "r1-TC-CON-01-cs", "failed")        # D-77: the sweep did not saturate the system
    res_p = run / "r1-TC-CON-01-cs" / "a1" / "result.json"
    _write(res_p, dict(_read(res_p), d77={"failed": True, "reasons": ["not saturated: client limit"]}))
    _set_status(run, "r1-TC-ING-01-cs", "invalid")

    rj, summary, html = _report(run)

    # serial: only round 2 of OS-OPT is pooled, and the query panel labels its rows by round
    q = next(q for q in rj["per_query"] if r2_os["queries"].get(q, {}).get("hot"))
    assert rj["per_query"][q]["os_median"] == pytest.approx(statistics.median(r2_os["queries"][q]["hot"]))
    panel = html.split('id="q-%s"' % q)[1].split("</section>")[0]
    assert "<td>OS-OPT</td><td>round 2</td>" in panel and "<td>OS-OPT</td><td>round 1</td>" not in panel
    # sweep: the failed unit's rate is shown as not scored and is left out of report.json
    assert rj["sweeps"]["TC-CON-01"]["ch"] is None and rj["sweeps"]["TC-CON-01"]["os"]
    assert "CH %s (not scored)" % fmt(base_rate) in summary
    # ingest: the campaign report's rates come from scored units only
    assert "ch" not in run_summary(str(run))["ingest"] and "os" in run_summary(str(run))["ingest"]


def test_a_sweep_where_no_step_met_the_target_shows_no_step_met(w1_run, copy_run, monkeypatch):
    monkeypatch.setenv("OBENCH_BOOT", "200")
    run = copy_run(w1_run)
    res_p = run / "r1-TC-CON-01-os" / "a1" / "result.json"
    res = _read(res_p)
    res["reading"] = {"max_rate_at_slo": 0.0, "best": None, "first_failing_step": res["steps"][0]["step"]}
    _write(res_p, res)
    rj, summary, html = _report(run)
    assert rj["sweeps"]["TC-CON-01"]["os"] is None
    assert "TC-CON-01 max rate at SLO (req/s): OS-OPT no step met, CH" in summary
    assert "OS-OPT no step met, CH" in html and "<td>no step met</td>" in html      # sweep card, knee table


def test_summary_lists_every_query_the_gates_left_out(w1_run, copy_run, monkeypatch):
    """The summary's exclusions come from the answer gate itself, not from the queries with hot samples: a query that
    failed to run on one system has none, and a G-20 exclusion is listed under its own line."""
    monkeypatch.setenv("OBENCH_BOOT", "200")
    run = copy_run(w1_run)
    v1 = run / "r1-TC-VAL-01-both" / "a1" / "validation.json"
    v2 = run / "r1-TC-VAL-02-both" / "a1" / "validation.json"
    doc = _read(v1)
    qs = [q for q in catalog.load().ids() if doc["summary"].get(q, {}).get("scored")]
    mismatch, failed, empty = qs[0], qs[1], qs[2]
    doc["summary"][mismatch].update(outcome="mismatch", scored=False)
    doc["summary"][failed].update(outcome="error", scored=False)
    _write(v1, doc)
    res_p = run / "r1-TC-SER-01-os" / "a1" / "result.json"         # no hot samples: it failed on OS-OPT
    res = _read(res_p)
    res["queries"].pop(failed)
    _write(res_p, res)
    doc = _read(v2)
    doc["summary"][empty]["g20"] = "fail"
    _write(v2, doc)
    _, summary, _ = _report(run)
    assert "- Excluded by the answer gate: %s, %s\n" % (mismatch, failed) in summary
    assert "- Not scored, answers empty on both systems (G-20): %s\n" % empty in summary


# ------------------------------------------------------------------ merged campaign report


def test_the_merged_report_of_two_rounds(w1_merged):
    doc = _read(w1_merged / "campaign-report.json")
    assert len(doc["runs"]) == 2
    common = doc["merged"]["common"]["ids"]
    assert len(common) >= 40 and doc["merged"]["overall"]["n"] == len(common)
    assert "w1-XS" in (w1_merged / "index.html").read_text()
    assert 'id="latency"' in (w1_merged / "concise.html").read_text()
    assert (w1_merged / "round-w1.html").exists() and (w1_merged / "round-w1b.html").exists()


# ------------------------------------------------------------------ W2 run


W2_SCORED = ["W%02d" % i for i in range(1, 20)]


def test_a_w2_run_loads_checks_and_times_the_w2_data(w2_run):
    st = _read(w2_run / "state.json")
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    lock = _read(w2_run / "versions.lock.json")
    assert lock["workload"] == "w2" and sorted(lock["schema_files"]) == [
        "clickhouse/w2/w2_logs.sql", "opensearch/obench-logs-index.json", "opensearch/w2/obench-w2-index.json"]
    for s in ("os", "cs"):
        res = _read(sorted(w2_run.glob("r1-TC-ING-01-%s/a*/result.json" % s))[-1])
        assert sorted(res["targets"]) == ["w2"] and res["rows"] == 1000000 and res["identity"] == {"w2": True}
        man = _read(sorted(w2_run.glob("r1-TC-ING-01-%s/a*/manifest.json" % s))[-1])
        assert man["targets"]["os_w2"].startswith("obench-w2-") and man["targets"]["w2_database"].endswith("_w2")
    rep = _read(w2_run / "report" / "report.json")
    assert rep["overall"]["n"] == 19 and sorted(rep["per_query"]) == sorted(W2_SCORED + [q + "R" for q in W2_SCORED])
    assert ">unscored</span>" in (w2_run / "report" / "index.html").read_text()   # D-365: W01R-W19R, never scored


def test_the_w2_merged_report_has_its_own_headline_in_both_views(w2_run, tmp_path):
    build_campaign([str(w2_run)], str(tmp_path / "m"), name="w2-S")
    doc = _read(tmp_path / "m" / "campaign-report.json")
    assert doc["workload"] == {"id": "w2", "note": W2_NOTE}
    assert doc["catalog"]["titles"]["W01"].startswith("Rows with one trace id")
    assert sorted(doc["merged"]["queries"]) == sorted(W2_SCORED + [q + "R" for q in W2_SCORED])
    assert doc["merged"]["common"]["ids"] == W2_SCORED and doc["merged"]["overall"]["n"] == 19   # the headline
    for f in ("index.html", "concise.html"):
        h = (tmp_path / "m" / f).read_text()
        assert escape(W2_NOTE) in h and ("over the 19 scored queries" in h or "19 scored" in h), f


def test_rounds_of_two_workloads_are_never_merged(w2_run, tmp_path):
    w1 = tmp_path / "w1"
    shutil.copytree(w2_run, w1)
    lock = _read(w1 / "versions.lock.json")
    lock.pop("workload")
    _write(w1 / "versions.lock.json", lock)
    with pytest.raises(ValueError, match="cannot be merged"):
        build_campaign([str(w2_run), str(w1)], str(tmp_path / "x"), name="mixed")
