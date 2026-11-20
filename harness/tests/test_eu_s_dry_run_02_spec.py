# SPDX-License-Identifier: Apache-2.0
"""campaigns/eu-s-dry-run-02.yaml: one P0 S round (TC-CAL-02 and Q0 included) on a new external OpenSearch 3.9
domain and ClickStack in eu-west-1, on stack EA1 in euw1-az2, at the dataset and frozen loader setting of
campaigns/eu-s-dry-run-01.yaml, with one merged report."""
from pathlib import Path

import yaml

from obench import catalog, cli, plan
from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX

ROOT = Path(__file__).resolve().parents[2]


def test_eu_s_dry_run_02_is_one_s_round_on_the_new_external_target_in_euw1_az2():
    s = load_spec(str(ROOT / "campaigns" / "eu-s-dry-run-02.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "eu-s-dry-run-01.yaml"))
    assert s.doc["name"] == "eu-s-dry-run-02"
    for k in ("topology", "region", "dataset", "frozen"):
        assert s.doc[k] == ref[k], k
    assert s.doc["pins"] == dict(ref["pins"], az_id="euw1-az2")
    assert s.doc["pins"]["os_version"] == "3.9.0" and s.doc["pins"]["os_label"] == "OS 3.9 (external)"
    assert s.doc["placements"] == {"euw1-az2": ["EA1"]}
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("eu-s-dry-run-02-a", "round", "EA1", 1, "plans/p0-S.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["S"]
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]        # one merged report
    run_id = "%s-%s" % ("p0eu2ea1", j.id)
    assert RUN_RX.match("p0eu2ea1") and len(run_id) == 26 <= 36              # the conductor run id is not cut
    text = (ROOT / "campaigns" / "eu-s-dry-run-02.yaml").read_text()
    assert "not confirmed" in text and "euw1-az2 3.18 / 3.52" in text and "or2.4xlarge.search" in text


def test_its_plan_runs_tc_cal_02_and_q0():
    p = plan.load(str(ROOT / "plans" / "p0-S.yaml"), catalog.load(), cli.executor_types())
    ids = [t.id for t in p.tests]
    assert ids.index("TC-CAL-02") == ids.index("TC-CAL-01") + 1 and "Q0" in p.test("TC-SER-01").queries
