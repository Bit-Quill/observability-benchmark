# SPDX-License-Identifier: Apache-2.0
"""campaigns/xs-dry-run-01.yaml: one P0 XS round on one kept stack, at the dataset, pins and frozen loader setting of
campaigns/p0-xs-v2.yaml, with one merged report."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec

ROOT = Path(__file__).resolve().parents[2]


def test_xs_dry_run_01_is_one_round_on_xa1_with_the_p0_xs_v2_settings():
    s = load_spec(str(ROOT / "campaigns" / "xs-dry-run-01.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "p0-xs-v2.yaml"))
    assert s.doc["name"] == "xs-dry-run-01" and s.doc["topology"] == ref["topology"] == "headline-v2"
    for k in ("pins", "frozen", "region"):
        assert s.doc[k] == ref[k], k
    assert s.doc["dataset"] == ref["dataset"]
    assert s.doc["dataset"]["tiers"] == {"XS": "datasets/v5/XS/42"}
    [j] = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == ("xs-dry-run-01", "round", "XA1", 1, "plans/p0-XS.yaml")
    assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["XS"]
    assert s.doc["placements"] == {"usw2-az2": ["XA1"]}
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report
    run_id = "p0xs1xa1-%s" % j.id
    assert len(run_id) == 22 <= 36                           # the conductor run id is not cut (engine: [:36])
