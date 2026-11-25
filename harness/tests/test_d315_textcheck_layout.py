# SPDX-License-Identifier: Apache-2.0
"""D-315: the text check (D-147) accepts the texts a run's OS-OPT logs layout renders (the D-303 newest-N sort, the
D-314 attribute filter) and still flags a changed catalog text on both layouts; the unscored catalog-form reading is
shown in both views and never scored."""
import copy

from obench import catalog, oslayout, render
from obench.backends import fake
from obench.context import render_context
from obench.report import logslayout, textcheck

ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1",
                                                       "pre_filter_shard_size": 1}}
REWRITTEN = ["Q2", "Q4", "Q6", "Q27", "Q28", "Q32", "Q35"]


def _validation(cat, env):
    rc = render_context(env, type("P", (), {"tier": "S"})(), cat, 1)
    entries = []
    for q in cat.queries.values():
        if not q.text("os", "ppl") or not q.text("cs", "chsql"):
            continue
        lit = render.literals(q, 1, 0, "hot", rc)
        entries.append({"qid": q.id, "literals": {k: v for k, v in lit.items() if not k.startswith("os_") and k not in (
            "clickhouse_database", "clickstack_database", "w2_database")},
            "ch_system": "cs", "texts": {"os": render.render(q, "os", "ppl", lit),
                                         "ch": render.render(q, "cs", "chsql", lit)}})
    return {"entries": entries}


def test_the_daily_texts_are_not_changed_texts_on_the_daily_layout():
    cat = catalog.load()
    v = _validation(cat, dict(fake.fake_env(), **ENV))
    assert textcheck.changed(cat, v, "daily") == {}
    # read as a single-layout run, the same recorded texts are the rewritten ones: flagged (H-92 before D-315)
    assert sorted(textcheck.changed(cat, v, None), key=lambda q: int(q[1:])) == REWRITTEN
    vs = _validation(cat, fake.fake_env())
    assert textcheck.changed(cat, vs, None) == {} and textcheck.changed(cat, vs, "single") == {}


def test_a_changed_catalog_text_is_still_flagged_on_both_layouts():
    cat = catalog.load()
    for env, lay in ((dict(fake.fake_env(), **ENV), "daily"), (fake.fake_env(), "single")):
        v = _validation(cat, env)
        for qid in ("Q2", "Q35", "Q7"):
            w = copy.deepcopy(v)
            e = next(x for x in w["entries"] if x["qid"] == qid)
            e["texts"]["os"] = e["texts"]["os"].replace("| stats", "| head 5 | stats").replace("| head 100", "| head 99")
            if e["texts"]["os"] == next(x for x in v["entries"] if x["qid"] == qid)["texts"]["os"]:
                e["texts"]["os"] += " | head 1"
            assert qid in textcheck.changed(cat, w, lay), (lay, qid)


def test_layout_template_is_the_rendered_form():
    cat = catalog.load()
    q = cat.queries["Q35"]
    t = textcheck.layout_template(q.text("os", "ppl"), "daily")
    assert "where like(resource.attributes.`cloud.region`, 'us-east-%')" in t and "${os_logs}" in t
    assert textcheck.layout_template(q.text("os", "ppl"), "single") == q.text("os", "ppl")
    assert "ts_bucket_5m" in textcheck.layout_template(cat.queries["Q32"].text("os", "ppl"), "daily")


def test_both_views_show_the_catalog_form_reading():
    daily = {"layout": "daily", "name": "obench-logs-d1", "objects": oslayout.object_names("obench-logs-d1"),
             "ser": {"Q2": 50.0, "Q32": 140.0, "Q35": 30.0},
             "catalog_form": {"Q2": {"median": 60.0, "n": 20, "errors": 0, "single": {"median": 80.0}},
                              "Q32": {"median": 1900.0, "n": 20, "errors": 0, "single": {"median": 70.0}},
                              "Q35": {"refused": "[query_string] is not supported on [resource.attributes.cloud.region]",
                                      "text": "x", "single": {"median": 40.0}}}}
    for concise in (False, True):
        h = logslayout.html({"d": daily}, concise=concise)
        assert "Catalog form, unscored (D-315)" in h and "never in the headline or a geomean" in h
        assert "catalog text refused: [query_string] is not supported" in h
        assert "0.75" in h and "27.14" in h            # Q2 layout effect 60/80; Q32 1900/70
        assert "0.83" in h and "0.07" in h             # Q2 rewrite effect 50/60; Q32 140/1900
        assert "n/a (catalog text refused on the daily layout)" in h
    daily["catalog_form"]["Q35"]["refused"] = ('HTTP 400: {\n "error": {"context": {"retryable": false}, "reason": '
                                              '"[query_string] is not supported on [x] for this index.", "code": "U"}}')
    h = logslayout.html({"d": daily})
    assert "catalog text refused: HTTP 400: [query_string] is not supported on [x] for this index.<" in h
    assert "retryable" not in h
    daily["catalog_form"]["Q2"]["single"] = {"absent": "the single logs index x is not on the domain (HTTP 404)"}
    assert "not on the domain (HTTP 404)" in logslayout.html({"d": daily})
