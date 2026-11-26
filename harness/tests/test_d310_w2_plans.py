# SPDX-License-Identifier: Apache-2.0
"""D-310: the W2 plans (plans/w2-{XS,S,M}.yaml): their tests and targets, and the S plan end to end on the fake
backend through the conductor (load, row check, storage, answer checks, serial tests) with the merged report's own
W2 headline in both views. D-365: `queries: all` runs the unscored companions W01R-W19R as well; TC-AA-01 (set aa19)
and the headline keep the 19 scored queries."""
import json
import os

import pytest

from obench import cli, conductor
from obench.backends import fake
from obench.select import Selection

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SAMPLE = os.path.join(ROOT, "samples", "w2")
TESTS = ["TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-CAL-01", "COMPAT", "TC-ING-01", "TC-STO-01",
         "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04", "TC-AA-01"]
# the fake qualification evidence has no merged-report shape (as in test_d294_ser_rerun)
ONLY = "TC-CAL-01,COMPAT,TC-ING-01,TC-STO-01,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,TC-SER-04,TC-AA-01"


@pytest.mark.parametrize("tier", ["XS", "S", "M"])
def test_the_plans(tier):
    p, cat = cli.load_plan(os.path.join(ROOT, "plans", "w2-%s.yaml" % tier))
    assert (p.workload, p.tier, p.rounds, p.systems) == ("w2", tier, 1, ["os", "cs"])
    assert [t.id for t in p.tests] == TESTS
    ing, sto = p.test("TC-ING-01"), p.test("TC-STO-01")
    assert ing.params["targets"] == {"os": ["w2"], "cs": ["w2"]} and ing.params["scored_targets"] == ["w2"]
    assert sto.params["targets"] == {"os": ["w2"], "cs": ["w2"]}
    scored = ["W%02d" % i for i in range(1, 20)]
    for tid in ("TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04"):
        assert p.test(tid).queries == scored + [q + "R" for q in scored], tid
    assert p.test("TC-AA-01").queries == scored
    assert p.test("TC-SER-04").systems == ["cs"]
    assert "G-15" not in p.test("COMPAT").params["gates"]


def _env():
    env = fake.fake_env()
    env["datasets_w2"] = {"S": {"manifest": os.path.join(SAMPLE, "XS.manifest.json"), "root": "fake://w2/S",
                                "pools": os.path.join(SAMPLE, "XS.pools.json")}}
    return env


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    p, cat = cli.load_plan(os.path.join(ROOT, "plans", "w2-S.yaml"))
    d = tmp_path_factory.mktemp("w2runs")
    r = conductor.run(p, cat, _env(), Selection.from_args(only=ONLY), str(d), run_id="w2s")
    return r, d / "w2s"


def test_the_s_plan_runs_end_to_end(run):
    r, rd = run
    assert r["state"] in ("archived", "reported"), r.get("halted")
    st = json.loads((rd / "state.json").read_text())
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    lock = json.loads((rd / "versions.lock.json").read_text())
    assert lock["workload"] == "w2" and sorted(lock["schema_files"]) == [
        "clickhouse/w2/w2_logs.sql", "opensearch/obench-logs-index.json", "opensearch/w2/obench-w2-index.json"]
    for s in ("os", "cs"):
        res = json.loads(sorted(rd.glob("r1-TC-ING-01-%s/a*/result.json" % s))[-1].read_text())
        assert sorted(res["targets"]) == ["w2"] and res["rows"] == 1000000 and res["identity"] == {"w2": True}
        man = json.loads(sorted(rd.glob("r1-TC-ING-01-%s/a*/manifest.json" % s))[-1].read_text())
        assert man["targets"]["os_w2"].startswith("obench-w2-") and man["targets"]["w2_database"].endswith("_w2")
        sto = json.loads(sorted(rd.glob("r1-TC-STO-01-%s/a*/result.json" % s))[-1].read_text())
        assert "w2" in json.dumps(sto)
    rep = json.loads((rd / "report" / "report.json").read_text())
    scored = ["W%02d" % i for i in range(1, 20)]
    assert rep["overall"]["n"] == 19 and sorted(rep["per_query"]) == sorted(scored + [q + "R" for q in scored])
    assert ">unscored</span>" in (rd / "report" / "index.html").read_text()   # D-365: W01R-W19R, never scored


def test_the_merged_report_has_its_own_w2_headline_in_both_views(run, tmp_path):
    _, rd = run
    from obench.report.campaign import W2_NOTE, build_campaign
    build_campaign([str(rd)], str(tmp_path / "m"), name="w2-S")
    doc = json.loads((tmp_path / "m" / "campaign-report.json").read_text())
    assert doc["workload"] == {"id": "w2", "note": W2_NOTE}
    assert doc["catalog"]["titles"]["W01"].startswith("Rows with one trace id")
    scored = ["W%02d" % i for i in range(1, 20)]
    assert sorted(doc["merged"]["queries"]) == sorted(scored + [q + "R" for q in scored])   # D-365: listed as well
    assert doc["merged"]["common"]["ids"] == scored and doc["merged"]["overall"]["n"] == 19   # the headline
    from html import escape
    for f in ("index.html", "concise.html"):
        h = (tmp_path / "m" / f).read_text()
        assert escape(W2_NOTE) in h, f
        assert "over the 19 scored queries" in h or "19 scored" in h, f


def test_rounds_of_two_workloads_are_never_merged(run, tmp_path):
    _, rd = run
    import shutil
    w1 = tmp_path / "w1"
    shutil.copytree(rd, w1)
    lock = json.loads((w1 / "versions.lock.json").read_text())
    lock.pop("workload")
    (w1 / "versions.lock.json").write_text(json.dumps(lock))
    from obench.report.campaign import build_campaign
    with pytest.raises(ValueError, match="cannot be merged"):
        build_campaign([str(rd), str(w1)], str(tmp_path / "x"), name="mixed")
