# SPDX-License-Identifier: Apache-2.0
"""campaigns/eu-xs-dry-run-01.yaml: one P0 XS round in eu-west-1 on an external OpenSearch domain (D-171) and
ClickStack, at the dataset and frozen loader setting of campaigns/xs-dry-run-01.yaml, with one merged report."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX, load_topologies

ROOT = Path(__file__).resolve().parents[2]


def test_eu_xs_dry_run_01_is_one_xs_round_on_the_external_target():
    s = load_spec(str(ROOT / "campaigns" / "eu-xs-dry-run-01.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "xs-dry-run-01.yaml"))
    assert s.doc["name"] == "eu-xs-dry-run-01" and s.doc["region"] == "eu-west-1"
    assert s.doc["topology"] == "headline-v2-extos"
    for k in ("dataset", "frozen"):
        assert s.doc[k] == ref[k], k
    assert s.doc["dataset"]["tiers"] == {"XS": "datasets/v5/XS/42"}
    p = s.doc["pins"]
    assert p["os_version"] == "3.9.0" and p["os_label"] == "OS 3.9 (external)" and p["ch_tag"] == ref["pins"]["ch_tag"]
    assert p["types"] == {"ch": "r8g.4xlarge", "client": "c7g.8xlarge"} and "os_service_software" not in p
    [(az, stacks)] = s.doc["placements"].items()
    assert az.startswith("euw1-az") and stacks == ["EA1"] and p["az_id"] == az
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("eu-xs-dry-run-01-a", "round", "EA1", 1, "plans/p0-XS.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["XS"]
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report
    stack_run = "p0eu1ea1"                                   # deployment p0eu1, stack EA1
    assert RUN_RX.match(stack_run)
    run_id = "%s-%s" % (stack_run, j.id)
    assert len(run_id) == 27 <= 36                           # the conductor run id is not cut (engine: [:36])


def test_the_external_topology_is_headline_v2_without_a_domain():
    t = load_topologies()
    x, v2 = t["headline-v2-extos"], t["headline-v2"]
    assert x["os"]["external"] is True and "external" not in v2["os"]
    assert {k: x["os"][k] for k in ("instance_type", "count", "masters", "ebs", "replicas")} == \
        {k: v2["os"][k] for k in ("instance_type", "count", "masters", "ebs", "replicas")}   # the declared shape
    for k in ("ch", "clients", "loader"):
        assert x[k] == v2[k], k
