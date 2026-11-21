# SPDX-License-Identifier: Apache-2.0
"""campaigns/eu-m-dry-run-01.yaml: one P0 M round on the external OpenSearch 3.9 domain and ClickStack in eu-west-1,
on stack EA1 in euw1-az2, at the dataset, pins, frozen loader settings and pre-built bodies of
campaigns/m-dry-run-03.yaml and the target, topology, placement and pins of campaigns/eu-s-dry-run-02.yaml, with one
merged report."""
from pathlib import Path

import yaml

from obench import catalog, cli, plan
from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX

ROOT = Path(__file__).resolve().parents[2]


def test_eu_m_dry_run_01_is_one_m_round_on_the_external_target_in_euw1_az2():
    s = load_spec(str(ROOT / "campaigns" / "eu-m-dry-run-01.yaml"))
    m = yaml.safe_load(open(ROOT / "campaigns" / "m-dry-run-03.yaml"))
    eu = yaml.safe_load(open(ROOT / "campaigns" / "eu-s-dry-run-02.yaml"))
    assert s.doc["name"] == "eu-m-dry-run-01"
    for k in ("dataset", "frozen"):
        assert s.doc[k] == m[k], k
    for k in ("topology", "region", "pins", "placements"):
        assert s.doc[k] == eu[k], k
    assert s.doc["dataset"]["tiers"] == {"M": "datasets/v5/M/42"}
    assert s.doc["dataset"]["pins"]["M"].startswith("ecb5f601")
    assert s.doc["dataset"]["prebuilt"]["M"]["manifest_sha256"].startswith("921c1cbe")
    assert s.doc["frozen"]["sweep-pb"]["os"] == {"conc": 144, "bulk_mb": 10, "prebuilt": True, "step": "os-c144-b10-pb"}
    assert s.doc["pins"]["os_version"] == "3.9.0" and s.doc["pins"]["os_label"] == "OS 3.9 (external)"
    assert s.doc["placements"] == {"euw1-az2": ["EA1"]}
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("eu-m-dry-run-01-a", "round", "EA1", 1, "plans/p0-M.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep", "sweep-pb"] and j.params["tiers"] == ["M"]
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]        # one merged report
    run_id = "%s-%s" % ("p0eu2ea1", j.id)
    assert RUN_RX.match("p0eu2ea1") and len(run_id) == 26 <= 36              # the conductor run id is not cut
    text = (ROOT / "campaigns" / "eu-m-dry-run-01.yaml").read_text()
    assert "not confirmed" in text and "euw1-az2 3.18 / 3.52" in text and "or2.4xlarge.search" in text
    assert "D-176" in text and "/<index>/_bulk" in text


def test_its_plan_runs_tc_cal_02_and_q0_at_tier_m():
    p = plan.load(str(ROOT / "plans" / "p0-M.yaml"), catalog.load(), cli.executor_types())
    ids = [t.id for t in p.tests]
    assert p.tier == "M" and ids.index("TC-CAL-02") == ids.index("TC-CAL-01") + 1
    assert "Q0" in p.test("TC-SER-01").queries
