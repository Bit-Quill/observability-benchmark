# SPDX-License-Identifier: Apache-2.0
"""Catalog explanations for the OS-OPT approximation mismatches seen on tier S: Q19 (t-digest p50 outside the rule),
Q20 and Q43 (HyperLogLog++ distinct traces more than 2% off the exact count) fill with the run's own numbers."""
from pathlib import Path

import yaml

from obench.report.evidence import fill_explain

ROOT = Path(__file__).resolve().parents[2]


def test_mismatch_texts_fill():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    qs = {q["id"]: q for q in (d["queries"] if isinstance(d, dict) else d)}
    sets = [{"details": {"worst_rel_err": {"os": 0.0246, "ch": 0.0}, "groups": 119}}]
    for q in ("Q19", "Q20", "Q43"):
        t = fill_explain(qs[q]["explain"]["mismatch"], sets, 12)
        assert "1 of 12 literal sets" in t and "OS-OPT 2.46%, CH 0%" in t and "{" not in t and "[[" not in t, q
        assert t.endswith("Kept as written, with no workaround."), q
    assert "over 119 compared groups" in fill_explain(qs["Q19"]["explain"]["mismatch"], sets, 12)
