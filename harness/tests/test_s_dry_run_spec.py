# SPDX-License-Identifier: Apache-2.0
"""campaigns/s-dry-run-01.yaml: two P0 S rounds on two kept stacks laid out as in P0 (round 1 in usw2-az2, round 2 in
usw2-az1), at the topology, dataset, pins and frozen loader setting of campaigns/p0-s-v2.yaml, with one merged
report."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec

ROOT = Path(__file__).resolve().parents[2]


def test_s_dry_run_01_is_two_rounds_on_sa_and_sb_with_the_p0_s_v2_settings():
    s = load_spec(str(ROOT / "campaigns" / "s-dry-run-01.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "p0-s-v2.yaml"))
    assert s.doc["name"] == "s-dry-run-01" and s.doc["topology"] == ref["topology"] == "headline-v2"
    for k in ("pins", "frozen", "region"):
        assert s.doc[k] == ref[k], k
    assert s.doc["dataset"] == ref["dataset"]
    assert s.doc["dataset"]["tiers"] == {"S": "datasets/v5/S/42"}
    assert s.doc["dataset"]["pins"]["S"].startswith("e369b49f")
    assert s.doc["placements"] == {"usw2-az2": ["SA"], "usw2-az1": ["SB"]}
    a, b = s.jobs
    assert (a.id, a.kind, a.stack, a.round, a.plan) == ("s-dry-run-01-a", "round", "SA", 1, "plans/p0-S.yaml")
    assert (b.id, b.kind, b.stack, b.round, b.plan) == ("s-dry-run-01-b", "round", "SB", 2, "plans/p0-S.yaml")
    for j in (a, b):
        assert not j.teardown and not j.needs and j.loader_from == ["sweep"] and j.params["tiers"] == ["S"]
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report of both rounds
    for j in (a, b):
        rid = "%s-%s" % ("s" * 8, j.id)                      # a stack run id of 8 characters, as the kept stacks have
        assert len(rid) == 23 <= 36                          # the conductor run id is not cut (engine: [:36])


def test_s_dry_run_02_is_s_dry_run_01_under_its_own_name_and_job_ids():
    """campaigns/s-dry-run-02.yaml (D-170): the same document as s-dry-run-01 apart from the name and the job ids."""
    one = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-01.yaml"))
    two = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-02.yaml"))
    assert two["name"] == "s-dry-run-02"
    assert [j["id"] for j in two["jobs"]] == ["s-dry-run-02-a", "s-dry-run-02-b"]
    strip = lambda d: dict(d, name=None, jobs=[dict(j, id=None) for j in d["jobs"]])   # noqa: E731
    assert strip(two) == strip(one)
    s = load_spec(str(ROOT / "campaigns" / "s-dry-run-02.yaml"))
    assert [(j.stack, j.round, j.teardown, j.needs) for j in s.jobs] == [("SA", 1, False, []), ("SB", 2, False, [])]
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]
    for j in s.jobs:
        for run in ("s" * 8, "s" * 12):                         # the kept stacks' length, and the longest run id
            assert len("%s-%s" % (run, j.id)) <= 36              # the conductor run id is not cut (engine: [:36])


def test_s_dry_run_03_is_s_dry_run_02_under_its_own_name_and_job_ids():
    """campaigns/s-dry-run-03.yaml (D-173): the same document as s-dry-run-02 apart from the name and the job ids."""
    two = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-02.yaml"))
    three = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-03.yaml"))
    assert three["name"] == "s-dry-run-03"
    assert [j["id"] for j in three["jobs"]] == ["s-dry-run-03-a", "s-dry-run-03-b"]
    strip = lambda d: dict(d, name=None, jobs=[dict(j, id=None) for j in d["jobs"]])   # noqa: E731
    assert strip(three) == strip(two)
    s = load_spec(str(ROOT / "campaigns" / "s-dry-run-03.yaml"))
    assert [(j.stack, j.round, j.teardown, j.needs) for j in s.jobs] == [("SA", 1, False, []), ("SB", 2, False, [])]
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]
    for j in s.jobs:
        for run in ("s" * 8, "s" * 12):
            assert len("%s-%s" % (run, j.id)) <= 36


def test_s_dry_run_04_is_s_dry_run_03_under_its_own_name_and_job_ids():
    """campaigns/s-dry-run-04.yaml (D-176): the same document as s-dry-run-03 apart from the name and the job ids."""
    three = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-03.yaml"))
    four = yaml.safe_load(open(ROOT / "campaigns" / "s-dry-run-04.yaml"))
    assert four["name"] == "s-dry-run-04"
    assert [j["id"] for j in four["jobs"]] == ["s-dry-run-04-a", "s-dry-run-04-b"]
    strip = lambda d: dict(d, name=None, jobs=[dict(j, id=None) for j in d["jobs"]])   # noqa: E731
    assert strip(four) == strip(three)
    s = load_spec(str(ROOT / "campaigns" / "s-dry-run-04.yaml"))
    assert [(j.stack, j.round, j.teardown, j.needs) for j in s.jobs] == [("SA", 1, False, []), ("SB", 2, False, [])]
    assert campreport.groups(type("E", (), {"spec": s})()) == [None]
    for j in s.jobs:
        for run in ("s" * 8, "s" * 12):
            assert len("%s-%s" % (run, j.id)) <= 36
