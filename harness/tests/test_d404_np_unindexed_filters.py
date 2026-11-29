# SPDX-License-Identifier: Apache-2.0
"""D-404: the no-pipeline layouts keep resource.attributes.service.name (ch-exact-np logs) and span_attributes.http.route
(improved-np spans) at index: false, and campaigns/p1-os39-np2*.yaml run with them."""
import copy
from pathlib import Path

import pytest

from obench import cli, oscomposite, oslayout, osspans
from obench.campaign.spec import load_spec
from obench.report import chexact

ROOT = Path(__file__).resolve().parents[2]


def _resource_attrs(b):
    return b["mappings"]["properties"]["resource"]["properties"]["attributes"]["properties"]


def _span_attrs(b):
    return b["mappings"]["properties"]["span_attributes"]["properties"]


def test_both_filter_fields_are_unindexed():
    logs = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    spans = osspans.body("obench-spans-i1", "improved-np")
    assert _resource_attrs(logs)["service.name"] == {"type": "keyword", "ignore_above": 8191, "index": False}
    assert _span_attrs(spans)["http.route"] == {"type": "keyword", "ignore_above": 8191, "index": False}
    # as on the layouts with a pipeline: the ch-exact file lists the same, the Improved template maps the route so
    ch = oslayout.chexact_body("obench-logs-r1", "ch-exact")
    assert _resource_attrs(ch)["service.name"] == _resource_attrs(logs)["service.name"]
    tpl = [t["span_attributes"] for t in spans["mappings"]["dynamic_templates"] if "span_attributes" in t][0]
    assert tpl["mapping"] == {"type": "keyword", "ignore_above": 8191, "index": False}


@pytest.mark.parametrize("body,attrs,field", [
    (lambda: oslayout.chexact_body("obench-logs-r1", "ch-exact-np"), _resource_attrs, "service.name"),
    (lambda: osspans.body("obench-spans-i1", "improved-np"), _span_attrs, "http.route"),
])
def test_an_index_with_the_field_indexed_fails_g22(body, attrs, field):
    b = body()
    assert oscomposite.check(b, copy.deepcopy(b["mappings"]), composite=True)["ok"]
    live = copy.deepcopy(b["mappings"])
    attrs({"mappings": live})[field].pop("index")            # created by the D-385 file: indexed (the default)
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and any(field in p and "index" in p for p in r["problems"]), r["problems"]


def test_reports_say_the_fields_are_unindexed():
    rows = {r[2] for r in chexact.rows("ch-exact-np")}
    assert "resource.attributes.service.name" not in rows and len(chexact.rows("ch-exact-np")) == len(
        chexact.rows("ch-exact"))
    srows = {r[2] for r in chexact.spans_rows("improved-np")}
    assert "span_attributes.http.route" not in srows and len(chexact.spans_rows("improved-np")) == len(
        chexact.SPANS_ROWS)
    assert "resource.attributes.service.name is not indexed either (D-404)" in oslayout.NP_FAIRNESS
    assert "span_attributes.http.route is not indexed (D-404)" in osspans.NP_FAIRNESS
    assert "indexed on OS-OPT only" not in oslayout.NP_FAIRNESS + osspans.NP_FAIRNESS


@pytest.mark.parametrize("tier", ["XS", "S", "M"])
def test_the_np2_plans_are_the_daily_full_plan_on_each_tier(tier):
    p = cli.load_plan(str(ROOT / "plans" / ("p1-np2-full-%s.yaml" % tier)))[0]
    r = cli.load_plan(str(ROOT / "plans" / "p1-nr1-daily-full-M.yaml"))[0]
    assert p.doc.get("name") == "p1-np2-full-%s" % tier and p.tier == tier and p.rounds == r.rounds
    assert [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in p.tests] == \
        [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in r.tests]


@pytest.mark.parametrize("name", ["p1-os39-np2.yaml", "p1-os39-np2-w2.yaml"])
def test_the_np2_specs_run_the_unindexed_layouts_with_both_caches_off(name):
    s = load_spec(str(ROOT / "campaigns" / name))
    assert s.doc["name"] == name[:-len(".yaml")]
    for j in s.jobs:
        assert j.kind == "round" and j.round == 1 and not j.teardown, j.id
        assert j.params["os_index_caches"] == "off"
        assert j.params["ch_query_settings"] == {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}
        assert j.params["os_expect_cluster_settings"] == {"search.concurrent.max_slice_count": "CPU"}
        tier = j.params["tiers"][0]
        if j.params.get("workload") == "w2":
            assert j.plan == "plans/w2-%s.yaml" % tier
        else:
            assert j.plan == "plans/p1-np2-full-%s.yaml" % tier
            assert j.params["os_logs_layout"] == {"layout": "ch-exact-np", "name": "obench-logs-r1"}
            assert j.params["os_spans_layout"] == {"layout": "improved-np", "name": "obench-spans-i1"}
    txt = (ROOT / "campaigns" / name).read_text()
    assert "amazonaws" not in txt and "arn:" not in txt
