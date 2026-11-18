# SPDX-License-Identifier: Apache-2.0
"""D-126: the P0 campaign on the D-123 volumes is two independent specs, p0-s-v2 (tier S, 100M) and p0-m-v2 (tier M,
1B), each with a ClickStack addendum (D-124) after every round and one merged report of its own."""
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec

ROOT = Path(__file__).resolve().parents[2]
SPECS = {"p0-xs-v2": ("XS", "plans/p0-XS.yaml", "plans/clickstack-XS.yaml"),        # D-127
         "p0-s-v2": ("S", "plans/p0-S.yaml", "plans/clickstack-S.yaml"),
         "p0-m-v2": ("M", "plans/p0-M.yaml", "plans/clickstack-M.yaml")}


def _spec(name):
    return load_spec(str(ROOT / "campaigns" / (name + ".yaml")))


@pytest.mark.parametrize("name", sorted(SPECS))
def test_one_tier_three_rounds_and_an_addendum_after_each(name):
    tier, plan, cs_plan = SPECS[name]
    s = _spec(name)
    ds = s.doc["dataset"]
    assert ds["tier"] == tier and list(ds["tiers"]) == [tier]
    rounds = [j for j in s.jobs if j.kind == "round"]
    adds = [j for j in s.jobs if j.kind == "addendum"]
    assert [j.round for j in rounds] == [1, 2, 3]
    assert all(j.plan == plan and j.params["tiers"] == [tier] and not j.teardown for j in rounds)
    ids = {j.id for j in s.jobs}
    assert all(set(j.needs) <= ids for j in s.jobs)         # nothing waits on a job of the other tier's spec
    assert sorted(a.after for a in adds) == sorted(j.id for j in rounds)
    by = {j.id: j for j in rounds}
    for a in adds:
        assert a.plan == cs_plan and a.stack == by[a.after].stack and a.round == by[a.after].round
        assert "run_signal" not in a.params                 # starts when its round is done
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report, rounds and addenda together


def test_the_specs_share_no_stack_and_m_reuses_its_pins():
    x, s, m = _spec("p0-xs-v2"), _spec("p0-s-v2"), _spec("p0-m-v2")
    stacks = [{j.stack for j in sp.jobs} for sp in (x, s, m)]
    assert sum(len(a) for a in stacks) == len(set().union(*stacks))
    assert x.doc["dataset"]["tiers"]["XS"] == "datasets/v4/XS/42"
    v1 = yaml.safe_load(open(ROOT / "campaigns" / "p0-sm-v1.yaml"))["dataset"]
    dm = m.doc["dataset"]
    assert dm["tiers"]["M"] == v1["tiers"]["M"] and dm["pins"]["M"] == v1["pins"]["M"] == dm["manifest_sha256"]
    assert dm["prebuilt"]["M"] == v1["prebuilt"]["M"]
    assert s.doc["dataset"]["tiers"]["S"] == "datasets/v4/S/42"
    assert not (ROOT / "campaigns" / "p0-sm-v2.yaml").exists()
