# SPDX-License-Identifier: Apache-2.0
"""D-148: the ClickStack comparison never shows the exporter's measurements. A `-ch` unit belongs to both comparisons
only when the plan runs its test on the ClickHouse hosts only (TC-ENV-* today, from the run's recorded steps); a
planned `-cs` unit that never ran is missing from the ClickStack report, not stood in for by the `-ch` unit."""
import json
import os
import shutil

import pytest

from obench import catalog, cli
from obench.report.model import RunModel, ch_schema, drop_other_schema, shared_units

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


def test_shared_units_come_from_the_planned_steps():
    state = {"steps": [
        {"test": "TC-ENV-01", "systems": ["ch"], "units": ["r1-TC-ENV-01-ch"]},
        {"test": "TC-SER-01", "systems": ["os", "ch", "cs"], "units": ["r1-TC-SER-01-os", "r1-TC-SER-01-ch",
                                                                       "r1-TC-SER-01-cs"]},
        {"test": "TC-VAL-01", "systems": ["os", "ch", "cs"], "units": ["r1-TC-VAL-01-both"]}]}
    assert shared_units(state) == {"r1-TC-ENV-01-ch"}
    ran = ["r1-TC-ENV-01-ch", "r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-VAL-01-both"]    # -cs never started
    assert drop_other_schema(ran, "cs", shared_units(state)) == ["r1-TC-ENV-01-ch", "r1-TC-SER-01-os",
                                                                 "r1-TC-VAL-01-both"]
    assert drop_other_schema(ran, "cs", set()) == ["r1-TC-SER-01-os", "r1-TC-VAL-01-both"]   # no recorded plan
    assert shared_units({}) == set()


def archived_plan(d) -> str:
    """The quick plan with both ClickHouse schemas, as runs recorded before D-158 ran it."""
    p = os.path.join(str(d), "quick-ch-cs.yaml")
    with open(p, "w") as f:
        f.write("schema: obench-plan/1\nextends: %s\nname: quick-ch-cs\nsystems: [os, ch, cs]\n" % QUICK)
    return p


@pytest.fixture(scope="module")
def run_cs(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("d148")
    assert cli.main(["run", "--plan", archived_plan(root), "--tier", "XS", "--round-index", "1", "--only",
                     "TC-ING-01,TC-SER-01", "--env", "fake", "--runs", str(root), "--run-id", "b"]) == 0
    return root / "b"


def _interrupted(run_cs, tmp_path):
    """The reviewer's case: exporter TC-SER-01 done, the ClickStack load done, ClickStack TC-SER-01 never started."""
    run = tmp_path / "run"
    shutil.copytree(run_cs, run)
    shutil.rmtree(run / "report", ignore_errors=True)
    shutil.rmtree(run / "report-clickstack", ignore_errors=True)
    assert (run / "r1-TC-ING-01-cs").is_dir() and (run / "r1-TC-SER-01-ch").is_dir()
    shutil.rmtree(run / "r1-TC-SER-01-cs")
    st = json.loads((run / "state.json").read_text())
    for step in st["steps"]:
        if step["test"] == "TC-SER-01":
            assert "cs" in step["systems"]
            step["status"] = "pending"
    (run / "state.json").write_text(json.dumps(st))
    return run


def test_clickstack_report_does_not_take_the_exporters_serial_unit(run_cs, tmp_path):
    run = _interrupted(run_cs, tmp_path)
    ex = RunModel(str(run))
    assert ex.scored_result("TC-SER-01", "ch", 1)                     # the exporter comparison has it
    with ch_schema("cs"):
        m = RunModel(str(run))
        assert m.unit("TC-SER-01", "ch", 1) is None and m.scored_result("TC-SER-01", "ch", 1) is None
        assert m.scored_result("TC-ING-01", "ch", 1)                   # the ClickStack load stands
        from obench.report.campaign_tests import read_run
        assert "r1-TC-SER-01-ch" not in read_run(str(run))["units"]


def test_clickstack_report_scores_no_query_from_the_exporter(run_cs, tmp_path):
    from obench.report.build import build
    run = _interrupted(run_cs, tmp_path)
    build(str(run))
    ex = json.loads((run / "report" / "report.json").read_text())
    cs = json.loads((run / "report-clickstack" / "report.json").read_text())
    assert ex["per_query"]                                             # OS-OPT / exporter is scored
    assert not cs["per_query"] and not (cs.get("overall") or {}).get("n")
