# SPDX-License-Identifier: Apache-2.0
"""D-358: the W2 workload alone on three new stacks that the instance deploys (D-340), one per tier (XS on WX, S on WS,
M on WM), each stack holding only its own W2 dataset and each job reporting under its own tier."""
import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml

from obench import cli, conductor
from obench.backends import fake
from obench.campaign import campreport
from obench.campaign.spec import load_spec
from obench.env import RUN_RX
from obench.select import Selection

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-w2n.yaml"
REF = ROOT / "campaigns" / "p1-os39-nr2.yaml"
JOBS = {"p1-w2n-xs": ("WX", "XS", 1.5), "p1-w2n-s": ("WS", "S", 2.5), "p1-w2n-m": ("WM", "M", 7.5)}
PARAMS = {"workload": "w2", "os_index_caches": "off",                                              # D-321, D-323
          "ch_query_settings": {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}}


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_the_spec():
    s = load_spec(str(SPEC))
    d, ref = s.doc, yaml.safe_load(REF.read_text())
    assert d["name"] == "p1-os39-w2n"
    for k in ("schema", "topology", "region", "frozen"):
        assert d[k] == ref[k], k
    assert {k: v for k, v in d["pins"].items() if k != "az_choice"} == \
        {k: v for k, v in ref["pins"].items() if k != "az_choice"}
    assert d["pins"]["os_service_software"] == "OpenSearch_3_9_R20261119-P2"            # D-343
    assert "three stacks" in d["pins"]["az_choice"]
    assert d["placements"] == {"euw1-az2": ["WX", "WS", "WM"]}
    # nr2's dataset plus tier XS of both workloads
    ds, rds = dict(d["dataset"]), dict(ref["dataset"])
    assert ds.pop("tiers") == dict(rds.pop("tiers"), XS="datasets/v5/XS/42")
    assert ds.pop("pins") == dict(rds.pop("pins"), XS=sha(ROOT / "samples" / "v5" / "XS.manifest.json"))
    assert ds.pop("w2_tiers") == dict(rds.pop("w2_tiers"), XS="datasets/w2/v3/XS/42")
    assert ds.pop("w2_pins") == dict(rds.pop("w2_pins"), XS=sha(ROOT / "samples" / "w2" / "XS.manifest.json"))
    assert ds == rds
    # D-312: every W2 tier is pinned by its manifest's SHA-256
    w2 = d["dataset"]
    assert set(w2["w2_pins"]) == set(w2["w2_tiers"]) == {"XS", "S", "M"}
    assert all(len(v) == 64 and int(v, 16) >= 0 for v in w2["w2_pins"].values())
    assert w2["w2_pins"]["XS"] == "389d5261c46e9e035dcb578070397fb2b5591fdd3e73f189ff6b8271d3189edc"
    assert {j.id: (j.stack, j.params["tiers"][0], j.estimate_h) for j in s.jobs} == JOBS
    for j in s.jobs:
        tier = j.params["tiers"][0]
        assert j.plan == "plans/w2-%s.yaml" % tier and j.kind == "round" and j.round == 1
        assert j.params == dict(PARAMS, tiers=[tier]) and j.loader_from == ["sweep"]
        assert not j.teardown and not j.needs and j.post_plan is None
        assert not {"data_from", "run_signal", "report_group"} & set(j.params)
        p = cli.load_plan(str(ROOT / j.plan))[0]
        assert p.workload == "w2" and p.tier == tier
        rid = "%s-%s" % ("p1eu1" + j.stack.lower(), j.id)
        assert RUN_RX.match(rid.split("-")[0]) and len(rid) <= 36
    assert d["estimate_h"] == max(j.estimate_h for j in s.jobs) == 7.5
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    for dec in ("D-311", "D-321", "D-323", "D-340", "D-343", "D-353", "D-358"):
        assert dec in txt, dec
    assert "--new-stack WX --new-stack WS --new-stack WM" in txt and "--stack " not in txt
    assert "ESTIMATE" not in txt


def test_the_xs_manifest_is_the_d348_data():
    man = json.loads((ROOT / "samples" / "w2" / "XS.manifest.json").read_text())
    assert man["workload"] == "w2" and man["rows"] == {"w2": 1000000} and man["seed"] == 42
    assert len(man["files"]) == 4 and sum(f["rows"] for f in man["files"]) == 1000000
    assert sum(f["bytes"] for f in man["files"]) == 205189754


def test_every_job_is_its_own_report_group():
    s = load_spec(str(SPEC))

    class Eng:
        spec = s
    gs = campreport.groups(Eng())
    assert sorted(gs) == sorted(t for _, t, _ in JOBS.values())
    for g in gs:
        assert [j.id for j in campreport.report_jobs(Eng(), g)] == [k for k, v in JOBS.items() if v[1] == g]


@pytest.mark.parametrize("tier", ["XS", "S", "M"])
def test_every_job_runs_end_to_end_on_the_fake_backend(tmp_path, tier):
    os.environ["OBENCH_BOOT"] = "200"
    s = load_spec(str(SPEC))
    job = next(j for j in s.jobs if j.params["tiers"] == [tier])
    p, cat = cli.load_plan(str(ROOT / job.plan))
    env = fake.fake_env()
    sample = ROOT / "samples" / "w2"
    env["datasets_w2"] = {tier: {"manifest": str(sample / "XS.manifest.json"), "root": "fake://w2",
                                 "pools": str(sample / "XS.pools.json")}}
    env["campaign"] = {"name": "p1-os39-w2n", "job": job.id}
    env["os_index_caches"] = job.params["os_index_caches"]
    env["ch_query_settings"] = dict(job.params["ch_query_settings"])
    sel = Selection.from_args(only="TC-CAL-01,COMPAT,TC-ING-01,TC-STO-01,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,"
                                   "TC-SER-04,TC-AA-01")
    r = conductor.run(p, cat, env, sel, str(tmp_path / "runs"), run_id="w2n", report=False)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    st = json.loads((tmp_path / "runs" / "w2n" / "state.json").read_text())
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    lock = json.loads((tmp_path / "runs" / "w2n" / "versions.lock.json").read_text())
    assert lock["workload"] == "w2"
