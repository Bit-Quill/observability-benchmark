# SPDX-License-Identifier: Apache-2.0
"""D-404: the no-pipeline layouts keep resource.attributes.service.name (ch-exact-np logs) and span_attributes.http.route
(improved-np spans) at index: false, and campaigns/p1-os39-np2*.yaml rerun the D-385 jobs with them under new names."""
import copy
import json
from pathlib import Path

import pytest
import yaml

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
def test_the_np2_plans_are_the_np1_plans_under_their_own_names(tier):
    p = cli.load_plan(str(ROOT / "plans" / ("p1-np2-full-%s.yaml" % tier)))[0]
    r = cli.load_plan(str(ROOT / "plans" / ("p1-np1-full-%s.yaml" % tier)))[0]
    assert p.doc.get("name") == "p1-np2-full-%s" % tier and p.tier == r.tier == tier and p.rounds == r.rounds
    assert [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in p.tests] == \
        [(t.id, t.type, t.phase, t.params, t.systems, t.rounds, t.queries) for t in r.tests]


@pytest.mark.parametrize("new,old,swap", [
    ("p1-os39-np2.yaml", "p1-os39-np1.yaml", lambda s: s.replace("np1", "np2")),
    ("p1-os39-np2-w2.yaml", "p1-os39-np1-w2.yaml", lambda s: s.replace("np1", "np2")),
])
def test_the_np2_specs_are_the_np1_specs_under_new_names(new, old, swap):
    a, b = load_spec(str(ROOT / "campaigns" / new)), load_spec(str(ROOT / "campaigns" / old))
    da, db = a.doc, yaml.safe_load((ROOT / "campaigns" / old).read_text())
    assert da["name"] == swap(db["name"])
    for k in ("schema", "topology", "region", "frozen", "placements", "dataset", "pins", "estimate_h"):
        assert da[k] == db[k], k
    ja, jb = {j.id: j for j in a.jobs}, {swap(j.id): j for j in b.jobs}
    assert set(ja) == set(jb)
    for jid, j in ja.items():
        o = jb[jid]
        assert (j.stack, j.kind, j.round, j.loader_from, j.estimate_h, j.teardown, j.plan) == (
            o.stack, o.kind, o.round, o.loader_from, o.estimate_h, o.teardown, swap(o.plan))
        assert j.run_needs == [swap(x) for x in o.run_needs]
        want = json.loads(swap(json.dumps(o.params, sort_keys=True)))
        assert j.params == want, jid
    txt = (ROOT / "campaigns" / new).read_text()
    assert "D-404" in txt and "np1" not in txt.split("schema: obench-campaign/1")[1]
    assert "amazonaws" not in txt and "arn:" not in txt
