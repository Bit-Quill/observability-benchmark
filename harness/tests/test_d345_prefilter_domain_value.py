# SPDX-License-Identifier: Apache-2.0
"""D-345: the benchmark never sets the shard pre-filter threshold; it reads the value in effect and its source before
the run (and again before each timed OS-OPT unit, D-316), and both views state it (a value the service set is never
called the default). Records of runs before D-345, when the benchmark asked the domain for a value, keep their own
sentences."""
import json
from pathlib import Path

import pytest

from obench import cli, conductor, oslayout
from obench.select import Selection, build_steps
from test_d299_daily_layout import ENV, FakeOs

ROOT = Path(__file__).resolve().parents[2]
P = oslayout.PREFILTER


def test_read_only_with_the_engine_default():
    o = FakeOs()
    rec = oslayout.prefilter_enter(ENV, o)
    assert rec["status"] == "recorded" and rec["effective"] == "128" and rec["source"] == "default"
    assert "requested" not in rec and not [c for c in o.calls if c[0] != "GET"]
    eff = oslayout.in_effect(ENV, o)
    t = oslayout.prefilter_text(rec, eff)
    assert t.startswith("%s was 128 (engine default) for every OpenSearch unit" % P)
    assert "A domain owner cannot change it on Amazon OpenSearch Service" in t and "not measured" not in t
    u = oslayout.unit_record(rec, eff)[P]
    assert u == {"status": "recorded", "effective": "128", "source": "default", "in_effect": eff}


def test_a_value_the_service_set_is_named_as_such():
    o = FakeOs()
    o.persistent[P] = "2"                       # set on the domain by the service, not by us
    rec = oslayout.prefilter_enter({}, o)       # the single layout reads it the same way
    assert rec["layout"] == "single" and rec["source"] == "persistent"
    t = oslayout.prefilter_text(rec, oslayout.in_effect({}, o))
    assert "was 2 (persistent cluster setting, set on the domain, not by the benchmark)" in t and "default" not in t
    assert o.persistent == {P: "2"} and not [c for c in o.calls if c[0] != "GET"]


def test_unreadable():
    class Unreadable(FakeOs):
        def json(self, method, path, body=None, timeout_s=None, ndjson=False):
            return (403, {"error": "no"}) if path.startswith("/_cluster/settings") else super().json(method, path, body)
    rec = oslayout.prefilter_enter(ENV, Unreadable())
    assert rec["status"] == "not readable" and oslayout.prefilter_text(rec) == "%s could not be read before the run." % P


def test_nothing_sets_it_any_more():
    for gone in ("prefilter", "prefilter_put", "prefilter_apply", "prefilter_exit"):
        assert not hasattr(oslayout, gone)
    for gone in ("prefilter_apply_before", "prefilter_exit"):
        assert not hasattr(conductor.Conductor, gone)


def test_the_layout_takes_no_pre_filter_key():
    oslayout.check(ENV)
    oslayout.check({})
    with pytest.raises(ValueError, match="pre_filter_shard_size is the domain's own setting"):
        oslayout.check({"os_logs_layout": {"layout": "daily", "name": "x", "pre_filter_shard_size": 1}})


def test_caches_are_read_after_the_load_before_the_first_other_os_step():
    """prefilter_steps now gives only the point where D-317 reads both systems' caches."""
    p = cli.load_plan(str(ROOT / "plans" / "p1-nr1-daily-S.yaml"))[0]
    steps = build_steps(p, Selection(round_index=1))
    keys = [s.key for s in steps]
    at = conductor.prefilter_steps(steps)
    assert keys.index(min(at, key=keys.index)) == keys.index("r1-TC-ING-01") + 1
    assert "r1-COMPAT" not in at and "r1-TC-ING-01" not in at and "r1-TC-SER-01" in at


def test_both_views_state_the_value_and_what_the_setting_does(tmp_path):
    from obench.report import logslayout
    run = tmp_path / "r"
    (run / "r1-TC-SER-01-os" / "a1").mkdir(parents=True)
    (run / "env.redacted.json").write_text(json.dumps(ENV))
    o = FakeOs()
    rec = oslayout.prefilter_enter(ENV, o)
    (run / oslayout.RECORD).write_text(json.dumps({"enter": [rec]}))
    man = {"os_query_settings": oslayout.unit_record(rec, oslayout.in_effect(ENV, o))}
    (run / "r1-TC-SER-01-os" / "a1" / "manifest.json").write_text(json.dumps(man))
    r = logslayout.run_record(str(run))
    assert r["pre_filter_in_effect"][0]["value"] == "128" and r["pre_filter_in_effect"][0]["units"] == ["r1-TC-SER-01-os"]
    for concise in (False, True):
        h = logslayout.html({"r": r}, concise=concise)
        assert "was 128 (engine default) for every OpenSearch unit" in h and "(D-345)" in h
        assert "docs.opensearch.org/latest/api-reference/search-apis/search/" in h and "not a documented fact" in h
        assert "requested" not in h and "not measured" not in h


def test_records_from_before_d343_keep_their_sentences():
    refused = {"layout": "daily", "requested": 1, "status": "refused", "put": {"http": 401}, "effective": "128",
               "source": "default"}
    t = oslayout.prefilter_text(refused, {"value": "128", "source": "default"})
    assert "requested 1, in effect 128 (engine default; the domain refused the setting, HTTP 401)" in t
    assert "was not measured" in t
    old = {"layout": "single", "requested": None, "status": "default", "effective": "128",
           "read": {"readable": True, "persistent": None, "transient": None, "default": "128"}}
    assert oslayout.prefilter_text(old) == "%s was 128 (engine default) for every unit." % P
