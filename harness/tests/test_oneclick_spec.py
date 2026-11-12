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
