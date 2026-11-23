# SPDX-License-Identifier: Apache-2.0
"""campaigns/flv2-*.yaml (D-252): per OpenSearch flavour one P0 S round, round 1 of plans/p0-S.yaml, on the kept stack
and OpenSearch side of its flv1 campaign, at the same tier S dataset, pins and frozen loader setting `sweep`."""
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX

ROOT = Path(__file__).resolve().parents[2]
C = ROOT / "campaigns"
FLAVOURS = {"flv2-os37": ("flv1-os37", "MB", "ssssssb5"), "flv2-os39-nomgr": ("flv1-os39-nomgr", "EA1", "sssssea1"),
            "flv2-os39-mgr": ("flv1-os39-mgr", "EA1", "sssssea1")}


def _y(name):
    return yaml.safe_load(open(C / (name + ".yaml")))


@pytest.mark.parametrize("name", sorted(FLAVOURS))
def test_flv2_is_one_s_round_on_the_flv1_stack(name):
    ref, stack, run = FLAVOURS[name]
    s, r = load_spec(str(C / (name + ".yaml"))), _y(ref)
    assert s.doc["name"] == name
    for k in ("topology", "region", "placements", "pins"):
        assert s.doc[k] == r[k], k
    ds, rd = s.doc["dataset"], r["dataset"]
    assert ds["tier"] == "S" and ds["tiers"] == {"S": rd["tiers"]["S"]} and ds["pins"] == {"S": rd["pins"]["S"]}
    assert ds["manifest_sha256"] == rd["pins"]["S"] and ds["samples"] == rd["samples"] and "prebuilt" not in ds
    assert s.doc["frozen"] == {"sweep": r["frozen"]["sweep"]}
    (j,) = s.jobs
    assert (j.id, j.kind, j.stack, j.round, j.plan) == (name + "-s", "round", stack, 1, "plans/p0-S.yaml")
    assert j.loader_from == ["sweep"] and j.params["tiers"] == ["S"] and not j.needs and not j.teardown
    assert j.post_plan is None
    rj = next(x for x in load_spec(str(C / (ref + ".yaml"))).jobs if x.id == ref + "-s")
    assert j.estimate_h == rj.estimate_h and abs(s.doc["estimate_h"] - j.estimate_h) < 1e-9
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]     # one tier: one merged report
    rid = "%s-%s" % (run, j.id)
    assert RUN_RX.match(run) and len(rid) <= 36
    assert "D-252" in (C / (name + ".yaml")).read_text()
