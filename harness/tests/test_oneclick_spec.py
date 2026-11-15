# SPDX-License-Identifier: Apache-2.0
"""deploy/oneclick.py reads the stacks and dataset pins from the campaign spec (round and quick jobs)."""
import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick"] = m
    spec.loader.exec_module(m)
    return m


def test_round_job_stacks(oc):
    s = yaml.safe_load(open(ROOT / "campaigns" / "smoke-v1.yaml"))
    assert oc.spec_stacks(s) == ["S1"]


def test_quick_job_own_stacks_only(oc):
    # quick-fresh deploys its own stacks; quick-v1 leases stacks of another campaign and deploys none of them
    assert oc.spec_stacks(yaml.safe_load(open(ROOT / "campaigns" / "quick-fresh.yaml"))) == ["Q1", "Q2"]
    assert oc.spec_stacks(yaml.safe_load(open(ROOT / "campaigns" / "quick-v1.yaml"))) == ["A"]


def test_every_pinned_tier_is_copied_against_its_pin(oc):
    ds = yaml.safe_load(open(ROOT / "campaigns" / "quick-fresh.yaml"))["dataset"]
    for t in ds["tiers"]:
        assert oc.tier_pin(ds, t) == ds["pins"][t]
    one = {"tier": "S", "manifest_sha256": "m", "tiers": {"S": "x", "XS": "y"}}
    assert oc.tier_pin(one, "S") == "m"
    assert oc.tier_pin(one, "XS") == ""


def test_vcpu_preflight_formula_and_breakdown(oc):
    topos = yaml.safe_load(open(ROOT / "infra" / "deploy" / "topologies.yaml"))
    # smoke: ClickHouse 3 x r8g.xlarge + clients 2 x c7g.2xlarge = 28 per stack; one stack needs 36
    v = oc.vcpu_check(topos["smoke"], 1, 32, 18, 3)
    assert (v["per_stack"], v["need"], v["free"], v["ok"]) == (28, 36, 14, False)
    assert v["lines"][0] == "vCPU per stack 28 = ClickHouse 3 x r8g.xlarge (12) + clients 2 x c7g.2xlarge (16)"
    assert "in use by 3 pending or running instance(s)" in v["lines"][2]
    assert "L-1216C47A" in v["error"] and "--desired-value 54" in v["error"]
    assert oc.vcpu_check(topos["smoke"], 1, 128, 18, 3)["ok"]
    assert not oc.vcpu_check(topos["smoke"], 1, 128, 18, 3, keep_free=80)["ok"]
    # headline: ClickHouse 3 x r8g.4xlarge + clients 2 x c7g.8xlarge = 112 per stack
    assert oc.vcpu_check(topos["headline"], 1, 1000, 0, 0)["need"] == 120
