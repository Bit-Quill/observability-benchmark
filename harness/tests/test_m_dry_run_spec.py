# SPDX-License-Identifier: Apache-2.0
"""campaigns/m-dry-run-01.yaml: two P0 M rounds on two kept stacks laid out as in p0-m-v2 (round 1 in usw2-az1, round 2
in usw2-az2), at the topology, dataset, pre-built bodies, pins and frozen loader settings of campaigns/p0-m-v2.yaml,
with one merged report."""
from pathlib import Path

import yaml

from obench.campaign import campreport
from obench.campaign.spec import load_spec

ROOT = Path(__file__).resolve().parents[2]


def test_m_dry_run_01_is_two_rounds_on_mb_and_ma_with_the_p0_m_v2_settings():
    s = load_spec(str(ROOT / "campaigns" / "m-dry-run-01.yaml"))
    ref = yaml.safe_load(open(ROOT / "campaigns" / "p0-m-v2.yaml"))
    assert s.doc["name"] == "m-dry-run-01" and s.doc["topology"] == ref["topology"] == "headline-v2"
    for k in ("pins", "frozen", "region"):
        assert s.doc[k] == ref[k], k
    assert s.doc["dataset"] == ref["dataset"]
    assert s.doc["dataset"]["tiers"] == {"M": "datasets/v5/M/42"}
    assert s.doc["dataset"]["pins"]["M"].startswith("ecb5f601")
    assert s.doc["dataset"]["prebuilt"]["M"] == {
        "prefix": "datasets/v5/M/42/os-bulk",
        "manifest_sha256": "921c1cbe20fe7e998f586a2305308b8ed1168183c56ae2ffd9aeb7f9ceeedf61"}
    assert s.doc["frozen"]["sweep-pb"]["os"]["step"] == "os-c144-b10-pb"
    assert s.doc["placements"] == {"usw2-az1": ["MB"], "usw2-az2": ["MA"]}
    a, b = s.jobs
    assert (a.id, a.kind, a.stack, a.round, a.plan) == ("m-dry-run-01-a", "round", "MB", 1, "plans/p0-M.yaml")
    assert (b.id, b.kind, b.stack, b.round, b.plan) == ("m-dry-run-01-b", "round", "MA", 2, "plans/p0-M.yaml")
    ref_jobs = {j["round"]: j for j in ref["jobs"]}
    for j in (a, b):
        assert not j.teardown and not j.needs and j.params["tiers"] == ["M"]
        assert j.loader_from == ref_jobs[j.round]["loader_from"] == ["sweep", "sweep-pb"]
    eng = type("E", (), {"spec": s})()
    assert campreport.groups(eng) == [None]                 # one merged report of both rounds
    for j in (a, b):
        rid = "%s-%s" % ("s" * 8, j.id)                      # a stack run id of 8 characters, as the kept stacks have
        assert len(rid) == 23 <= 36                          # the conductor run id is not cut (engine: [:36])


def test_m_dry_run_02_is_m_dry_run_01_under_its_own_name_and_job_ids():
    one = yaml.safe_load(open(ROOT / "campaigns" / "m-dry-run-01.yaml"))
    two = load_spec(str(ROOT / "campaigns" / "m-dry-run-02.yaml"))
    assert two.doc["name"] == "m-dry-run-02"
    assert [j.id for j in two.jobs] == ["m-dry-run-02-a", "m-dry-run-02-b"]
    strip = lambda d: {k: v for k, v in d.items() if k not in ("name", "jobs")}
    assert strip(two.doc) == strip(one)
    for a, b in zip(two.doc["jobs"], one["jobs"]):
        assert dict(a, id=None) == dict(b, id=None)
    for j in two.jobs:
        assert len("%s-%s" % ("s" * 8, j.id)) == 23 <= 36


def test_m_dry_run_03_is_m_dry_run_02_under_its_own_name_and_job_ids():
    two = yaml.safe_load(open(ROOT / "campaigns" / "m-dry-run-02.yaml"))
    three = load_spec(str(ROOT / "campaigns" / "m-dry-run-03.yaml"))
    assert three.doc["name"] == "m-dry-run-03"
    assert [j.id for j in three.jobs] == ["m-dry-run-03-a", "m-dry-run-03-b"]
    assert [j.stack for j in three.jobs] == ["MB", "MA"] and three.doc["placements"] == {"usw2-az1": ["MB"],
                                                                                         "usw2-az2": ["MA"]}
    strip = lambda d: {k: v for k, v in d.items() if k not in ("name", "jobs")}
    assert strip(three.doc) == strip(two)
    for a, b in zip(three.doc["jobs"], two["jobs"]):
        # D-185: m-dry-run-03 runs the over-limit probe as a post-plan (its rounds started before TC-SER-06)
        assert a.pop("post_plan") == "plans/p0-M-overlimit.yaml"
        assert dict(a, id=None) == dict(b, id=None)
    for j in three.jobs:
        assert len("%s-%s" % ("s" * 8, j.id)) == 23 <= 36
