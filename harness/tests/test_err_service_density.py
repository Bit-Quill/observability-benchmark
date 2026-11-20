# SPDX-License-Identifier: Apache-2.0
"""The density rule of a windowed pool (params.yaml `density`, err_service): an element is used for a window only
when its value's rows expected inside the window (its count in pools.json#severity_error_share over the union of the
value's intervals, times the overlap) reach min_rows. A dataset whose pools.json has no such count keeps the overlap
rule. Synthetic values only."""
import os

import yaml

from obench import catalog
from obench.render import Pools, parse_ts

WEEK = 7 * 86400
SPEC = {"err_service": {"source": "pools.json#error_services", "by": "overlap",
                        "density": {"source": "pools.json#severity_error_share", "min_rows": 10}}}


def _doc(share=True):
    d = {"error_services": [
        {"value": "busy", "from": "2026-01-01 00:00:00", "to": "2026-01-08 00:00:00"},       # 53 per 15 minutes
        {"value": "sparse", "from": "2026-01-01 00:00:00", "to": "2026-01-08 00:00:00"},     # 4.5 per 15 minutes
        {"value": "burst", "from": "2026-01-07 23:10:00", "to": "2026-01-07 23:25:00"},      # 38 in 15 minutes
        {"value": "busy", "from": "2026-01-07 22:30:00", "to": "2026-01-07 22:50:00"}]}      # inside its other one
    if share:
        d["severity_error_share"] = {"busy": {"error_rows": 35627, "rows": 1}, "sparse": {"error_rows": 3053},
                                     "burst": {"error_rows": 38}}
    return d


def _win(a, minutes=15):
    t0 = parse_ts(a)
    return t0, t0 + minutes * 60


def test_density_keeps_the_values_with_rows_in_the_window():
    p = Pools(SPEC, _doc())
    t0, t1 = _win("2026-01-05 10:00:00")
    assert p.windowed("err_service", None, t0, t1, "val") == ["busy"]
    # a 6-hour window has room for the sparse service too
    assert p.windowed("err_service", None, t0, t0 + 6 * 3600, "val") == ["busy", "sparse"]
    # the burst counts only by its overlap: 5 of its 15 minutes (12.7 rows) pass, 3 minutes (7.6) do not
    t0, t1 = _win("2026-01-07 23:20:00")
    assert "burst" in p.windowed("err_service", None, t0, t1, "val")
    t0, t1 = _win("2026-01-07 23:22:00")
    assert "burst" not in p.windowed("err_service", None, t0, t1, "val")
    # the union of a value's intervals is counted once: busy's second element lies inside its first
    assert abs(p._rates(SPEC["err_service"], _doc()["error_services"])["busy"] - 35627.0 / WEEK) < 1e-12


def test_without_the_count_the_overlap_rule_alone_applies():
    p = Pools(SPEC, _doc(share=False))
    t0, t1 = _win("2026-01-05 10:00:00")
    assert p.windowed("err_service", None, t0, t1, "val") == ["busy", "sparse"]


def test_catalog_err_service_uses_the_density_rule():
    sp = catalog.load().params["pools"]["err_service"]
    assert sp["by"] == "overlap" and sp["density"] == {"source": "pools.json#severity_error_share", "min_rows": 10}
    # the committed v5 XS pools: frontend and recommendation have rows in every 15-minute window
    root = catalog.REPO_ROOT
    with open(os.path.join(root, "samples", "v5", "XS.pools.json")) as f:
        doc = yaml.safe_load(f)
    p = Pools({"err_service": sp}, doc)
    t0, t1 = _win("2026-01-03 04:00:00")
    assert p.windowed("err_service", None, t0, t1, "val") == ["frontend", "recommendation"]
