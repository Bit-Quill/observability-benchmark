# SPDX-License-Identifier: Apache-2.0
"""D-126: the P0 campaign on the D-123 volumes is independent specs, p0-xs-v2, p0-s-v2 (tier S, 100M) and p0-m-v2
(tier M, 1B), each with one merged report of its own; ClickStack runs inside every round (D-140, D-144), so no spec has
an addendum job."""
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec

ROOT = Path(__file__).resolve().parents[2]
SPECS = {"p0-xs-v2": ("XS", "plans/p0-XS.yaml"),        # D-129
         "p0-s-v2": ("S", "plans/p0-S.yaml"),
         "p0-m-v2": ("M", "plans/p0-M.yaml")}


def _spec(name):
    return load_spec(str(ROOT / "campaigns" / (name + ".yaml")))


@pytest.mark.parametrize("name", sorted(SPECS))
def test_one_tier_three_rounds_and_no_addendum(name):
    tier, plan = SPECS[name]
    s = _spec(name)
    ds = s.doc["dataset"]
    assert ds["tier"] == tier and list(ds["tiers"]) == [tier]
    rounds = [j for j in s.jobs if j.kind == "round"]
    assert [j.round for j in rounds] == [1, 2, 3] and not [j for j in s.jobs if j.kind == "addendum"]
    assert all(j.plan == plan and j.params["tiers"] == [tier] and not j.teardown for j in rounds)
    ids = {j.id for j in s.jobs}
    assert all(set(j.needs) <= ids for j in s.jobs)         # nothing waits on a job of the other tier's spec
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report


def test_the_specs_share_no_stack_and_m_reads_v5():
    x, s, m = _spec("p0-xs-v2"), _spec("p0-s-v2"), _spec("p0-m-v2")
    stacks = [{j.stack for j in sp.jobs} for sp in (x, s, m)]
    assert sum(len(a) for a in stacks) == len(set().union(*stacks))
    assert x.doc["dataset"]["tiers"]["XS"] == "datasets/v5/XS/42"                  # D-164
    # D-167: M v5 from seed v4 (samples/v5/M), with its own typed pre-built bodies; p0-sm-v1 keeps the v3 pins
    import hashlib
    v1 = yaml.safe_load(open(ROOT / "campaigns" / "p0-sm-v1.yaml"))["dataset"]
    dm = m.doc["dataset"]
    ref = hashlib.sha256(open(ROOT / "samples" / "v5" / "M.manifest.json", "rb").read()).hexdigest()
    assert dm["tiers"]["M"] == "datasets/v5/M/42" and dm["pins"]["M"] == dm["manifest_sha256"] == ref
    assert dm["prebuilt"]["M"]["prefix"] == "datasets/v5/M/42/os-bulk"
    assert v1["tiers"]["M"] == "datasets/v3/M/42" and dm["prebuilt"]["M"] != v1["prebuilt"]["M"]
    assert s.doc["dataset"]["tiers"]["S"] == "datasets/v5/S/42"                    # D-164
    assert not (ROOT / "campaigns" / "p0-sm-v2.yaml").exists()
