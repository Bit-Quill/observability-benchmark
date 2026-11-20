# SPDX-License-Identifier: Apache-2.0
"""campaigns/eu-s-dry-run-01.yaml: one P0 S round on the external OpenSearch 3.9 domain and ClickStack in eu-west-1,
on the kept stack EA1, at the dataset and frozen loader setting of campaigns/s-dry-run-04.yaml and the external target
pins of campaigns/eu-xs-dry-run-03.yaml, with one merged report."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX

ROOT = Path(__file__).resolve().parents[2]


def test_eu_s_dry_run_01_is_one_s_round_on_the_external_target():
    s = load_spec(str(ROOT / "campaigns" / "eu-s-dry-run-01.yaml"))
    xs = yaml.safe_load(open(ROOT / "campaigns" / "eu-xs-dry-run-03.yaml"))
    sref = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-04.yaml"))
    assert s.doc["name"] == "eu-s-dry-run-01"
    for k in ("topology", "region", "pins", "placements"):
        assert s.doc[k] == xs[k], k
    assert s.doc["pins"]["os_version"] == "3.9.0" and s.doc["pins"]["os_label"] == "OS 3.9 (external)"
    for k in ("dataset", "frozen"):
        assert s.doc[k] == sref[k], k
    assert s.doc["dataset"]["tiers"] == {"S": "datasets/v5/S/42"}
    assert s.doc["dataset"]["pins"]["S"].startswith("e369b49f")
    assert s.doc["frozen"]["sweep"]["os"]["conc"] == 96 and s.doc["frozen"]["sweep"]["ch"]["conc"] == 12
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("eu-s-dry-run-01-a", "round", "EA1", 1, "plans/p0-S.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["S"]
    assert s.doc["placements"] == {"euw1-az3": ["EA1"]}
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]        # one merged report
    stack_run = "p0eu1ea1"
    assert RUN_RX.match(stack_run)
    run_id = "%s-%s" % (stack_run, j.id)
    assert len(run_id) == 26 <= 36                           # the conductor run id is not cut (engine: [:36])
