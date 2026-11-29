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
