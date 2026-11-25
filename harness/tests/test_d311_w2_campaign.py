# SPDX-License-Identifier: Apache-2.0
"""D-311: Mission Control and the campaign engine for W2 jobs: the load progress of a W2 job reads the W2 manifest
(`rows.w2`), a W1 job's totals are unchanged."""
import io
import json

from obench.mc import publish as P


class _S3:
    def __init__(self, docs):
        self.docs, self.keys = docs, []

    def get_object(self, Bucket, Key):
        self.keys.append(Key)
        return {"Body": io.BytesIO(json.dumps(self.docs[Key]).encode())}


def _pub(s3):
    p = P.Publisher.__new__(P.Publisher)
    p._totals = {}
    p.session = lambda acct: type("S", (), {"client": lambda self, n: s3})()
    return p


SPEC_DOC = {"dataset": {"tier": "M", "tiers": {"S": "datasets/v5/S/42", "M": "datasets/v5/M/42"},
                    "w2_tiers": {"S": "datasets/w2/v1/S/42", "M": "datasets/w2/v1/M/42"}}}
DOCS = {"datasets/v5/M/42/manifest.json": {"rows": {"logs": 10, "spans": 5}},
        "datasets/w2/v1/S/42/manifest.json": {"workload": "w2", "rows": {"w2": 100}}}


def test_a_w2_jobs_load_total_is_its_tables_rows():
    s3 = _S3(DOCS)
    t = _pub(s3).load_totals("r-w2", "a", {"bucket": "b"}, SPEC_DOC, {"params": {"workload": "w2", "tiers": ["S"]}})
    assert t == {"os": 100, "ch": 100, "cs": 100} and s3.keys == ["datasets/w2/v1/S/42/manifest.json"]


def test_a_w1_jobs_load_total_is_unchanged():
    s3 = _S3(DOCS)
    assert _pub(s3).load_totals("r-w1", "a", {"bucket": "b"}, SPEC_DOC) == {"os": 15, "ch": 15, "cs": 15}
    assert _pub(_S3(DOCS)).load_totals("r", "a", {"bucket": "b"}, SPEC_DOC, {"params": {}}) == {"os": 15, "ch": 15,
                                                                                               "cs": 15}


# ---------------------------------------------------------------- the W2 campaign spec (campaigns/p1-os39-nr2.yaml)
import os  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
import yaml  # noqa: E402

from obench import cli, conductor  # noqa: E402
from obench.backends import fake  # noqa: E402
from obench.campaign.spec import load_spec  # noqa: E402
from obench.select import Selection  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "campaigns" / "p1-os39-nr2.yaml"


def test_the_spec():
    s = load_spec(str(SPEC))
    ref = yaml.safe_load((ROOT / "campaigns" / "p1-os39-nr1.yaml").read_text())
    d = s.doc
    for k in ("schema", "topology", "region", "pins", "frozen"):
        assert d[k] == ref[k], k
    # D-325: the next round adds SB and MB; W2 stays on SA and MA, in the same AZ ID
    assert d["placements"] == {"euw1-az2": ["SA", "MA"]} and set(d["placements"]["euw1-az2"]) <= set(
        ref["placements"]["euw1-az2"])
    for k in ("tier", "tiers", "pins", "manifest_sha256"):
        assert d["dataset"][k] == ref["dataset"][k], k
    assert d["name"] == "p1-os39-nr2" and set(d["dataset"]["w2_tiers"]) == {"S", "M"}
    assert [(j.id, j.stack, j.plan) for j in s.jobs] == [("p1-nr2-w2-s", "SA", "plans/w2-S.yaml"),
                                                       ("p1-nr2-w2-m", "MA", "plans/w2-M.yaml")]
    for j in s.jobs:
        tier = j.plan.split("-")[-1][:-5]
        assert j.params == {"tiers": [tier], "workload": "w2", "os_index_caches": "off",          # D-321, D-323
                            "ch_query_settings": {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}} \
            and not j.teardown and not j.needs
        assert "run_signal" not in j.params and j.post_plan is None and "data_from" not in j.params
        p = cli.load_plan(str(ROOT / j.plan))[0]
        assert p.workload == "w2" and p.tier == tier
        assert j.estimate_h and j.estimate_h <= d["estimate_h"]
    # D-312: every W2 tier is pinned by its manifest's SHA-256
    assert set(d["dataset"]["w2_pins"]) == set(d["dataset"]["w2_tiers"]) == {"S", "M"}
    assert all(len(v) == 64 and int(v, 16) >= 0 for v in d["dataset"]["w2_pins"].values())
    txt = SPEC.read_text()
    assert "amazonaws" not in txt and "arn:" not in txt and "obench-data" not in txt
    assert not [w for w in txt.replace(",", " ").split() if w.isdigit() and len(w) == 12]
    assert "D-311" in txt and "campaign-add.sh" in txt and "ESTIMATE" not in txt


@pytest.mark.parametrize("tier", ["S", "M"])
def test_every_job_runs_end_to_end_on_the_fake_backend(tmp_path, tier):
    os.environ["OBENCH_BOOT"] = "200"
    p, cat = cli.load_plan(str(ROOT / "plans" / ("w2-%s.yaml" % tier)))
    s = load_spec(str(SPEC))
    job = next(j for j in s.jobs if j.id == "p1-nr2-w2-%s" % tier.lower())
    env = fake.fake_env()
    sample = ROOT / "samples" / "w2"
    env["datasets_w2"] = {tier: {"manifest": str(sample / "XS.manifest.json"), "root": "fake://w2",
                                 "pools": str(sample / "XS.pools.json")}}
    env["campaign"] = {"name": "p1-os39-nr2", "job": job.id}
    sel = Selection.from_args(only="TC-CAL-01,COMPAT,TC-ING-01,TC-STO-01,TC-VAL-01,TC-VAL-02,TC-SER-02,TC-SER-01,"
                                   "TC-SER-04,TC-AA-01")
    r = conductor.run(p, cat, env, sel, str(tmp_path / "runs"), run_id="w2", report=False)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    st = json.loads((tmp_path / "runs" / "w2" / "state.json").read_text())
    assert all(x["status"] == "done" for x in st["steps"]), [(x["key"], x["status"]) for x in st["steps"]]
    lock = json.loads((tmp_path / "runs" / "w2" / "versions.lock.json").read_text())
    assert lock["workload"] == "w2"
