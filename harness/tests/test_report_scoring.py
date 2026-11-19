# SPDX-License-Identifier: Apache-2.0
"""The round report scores only units that ended as done and fail no blocking gate: the suite ratios, the summary's
rates, report.json, the cost and the campaign's ingest rates leave out invalid, failed (D-77) and skipped units. A
sweep where no step met its target shows "no step met"."""
import json
import os
import shutil
import statistics

import pytest

from obench import catalog, cli
from obench.report.build import build
from obench.report.campaign import run_summary
from obench.report.html import fmt

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


@pytest.fixture(scope="module")
def base_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("scoring")
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-CON-01,TC-ING-01", "--env", "fake", "--runs", str(root), "--run-id", "base"]) == 0
    return root / "base"


def _copy(base_run, tmp_path):
    run = tmp_path / "run"
    shutil.copytree(base_run, run)
    shutil.rmtree(run / "report", ignore_errors=True)
    return run


def _read(path):
    return json.loads(path.read_text())


def _write(path, doc):
    path.write_text(json.dumps(doc))


def _set_status(run, unit, status):
    p = run / unit / "manifest.json"
    um = _read(p)
    um["attempts"][-1]["status"] = status
    _write(p, um)


def _report(run):
    build(str(run))
    rep = run / "report"
    return _read(rep / "report.json"), (rep / "summary.md").read_text(), (rep / "index.html").read_text()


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


def test_units_that_are_not_scored_stay_out_of_the_scores(base_run, tmp_path):
    base_rate = _read(base_run / "r1-TC-CON-01-cs" / "a1" / "result.json")["reading"]["max_rate_at_slo"]
    run = _copy(base_run, tmp_path)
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
    assert "<td>ClickHouse (ClickStack)</td><td>round 1</td>" in panel     # D-139, D-158: this comparison's schema

    # sweep: the failed unit's rate is shown as not scored and is left out of report.json
    assert rj["sweeps"]["TC-CON-01"]["ch"] is None and rj["sweeps"]["TC-CON-01"]["os"]
    assert "CH %s (not scored)" % fmt(base_rate) in summary

    # ingest: the campaign report's rates come from scored units only
    assert "ch" not in run_summary(str(run))["ingest"] and "os" in run_summary(str(run))["ingest"]


def test_a_sweep_where_no_step_met_the_target_shows_no_step_met(base_run, tmp_path):
    run = _copy(base_run, tmp_path)
    res_p = run / "r1-TC-CON-01-os" / "a1" / "result.json"
    res = _read(res_p)
    res["reading"] = {"max_rate_at_slo": 0.0, "best": None, "first_failing_step": res["steps"][0]["step"]}
    _write(res_p, res)

    rj, summary, html = _report(run)

    assert rj["sweeps"]["TC-CON-01"]["os"] is None
    assert "TC-CON-01 max rate at SLO (req/s): OS-OPT no step met, CH" in summary
    assert "OS-OPT no step met, CH" in html and "<td>no step met</td>" in html      # sweep card, knee table


def test_summary_lists_every_query_the_gates_left_out(tmp_path):
    """The summary's exclusions come from the answer gate itself, not from the queries with hot samples: a query that
    failed to run on one system has none and was left out of the line, and a G-20 exclusion was listed under the
    answer gate."""
    root = tmp_path / "runs"
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-VAL-01,TC-VAL-02,TC-SER-01", "--env", "fake", "--runs", str(root), "--run-id", "v"]) == 0
    run = root / "v"
    shutil.rmtree(run / "report", ignore_errors=True)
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

