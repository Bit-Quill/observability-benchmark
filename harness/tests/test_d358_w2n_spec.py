# SPDX-License-Identifier: Apache-2.0
"""The W2 campaign (campaigns/p1-os39-np2-w2.yaml): one stack per tier (XS on WX, S on WS, M on WM), each holding only
its own W2 dataset, each job reporting under its own tier and running end to end on the fake backend."""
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
SPEC = ROOT / "campaigns" / "p1-os39-np2-w2.yaml"
JOBS = {"p1-np2-w2-xs": ("WX", "XS", 0.5), "p1-np2-w2-s": ("WS", "S", 1.5), "p1-np2-w2-m": ("WM", "M", 6.5)}
PARAMS = {"workload": "w2", "os_index_caches": "off",                                              # D-321, D-323
          "ch_query_settings": {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}}


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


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
    env["campaign"] = {"name": "p1-os39-np2-w2", "job": job.id}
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
