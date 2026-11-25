# SPDX-License-Identifier: Apache-2.0
"""D-316: the daily layout's pre-filter is set after the logs load; the value in effect is read back before each timed
OS-OPT unit with its source, and both views label the results with the requested value, the value in effect and the
source (a value the service set is never called the default)."""
from pathlib import Path

from obench import cli, conductor, oslayout
from obench.select import Selection, build_steps
from test_d299_daily_layout import ENV, FakeOs

ROOT = Path(__file__).resolve().parents[2]
P = oslayout.PREFILTER


def test_refused_with_the_engine_default_in_effect():
    o = FakeOs(refuse_settings=True)
    rec = oslayout.prefilter_enter(ENV, o, apply=False)
    assert rec["status"] == "pending" and "put" not in rec          # nothing is sent before the load
    rec = oslayout.prefilter_apply(ENV, rec, o)
    eff = oslayout.in_effect(ENV, o)
    assert rec["status"] == "refused" and eff == dict(eff, value="128", source="default")
    t = oslayout.prefilter_text(rec, eff)
    assert "requested 1, in effect 128 (engine default; the domain refused the setting, HTTP 401)" in t
    assert "The requested configuration (pre-filter 1) was not measured" in t
    u = oslayout.unit_record(rec, eff)[P]
    assert u["effective"] == "128" and u["source"] == "default" and u["in_effect"]["value"] == "128"


def test_refused_with_a_service_set_persistent_value():
    o = FakeOs(refuse_settings=True)
    o.persistent[P] = "1"                       # set on the domain by the service, not by us
    rec = oslayout.prefilter_apply(ENV, oslayout.prefilter_enter(ENV, o, apply=False), o)
    eff = oslayout.in_effect(ENV, o)
    assert rec["status"] == "refused" and eff["value"] == "1" and eff["source"] == "persistent"
    t = oslayout.prefilter_text(rec, eff)
    assert "in effect 1 (persistent cluster setting, set on the domain, not by the benchmark; the domain refused" in t
    assert "default (1)" not in t and "not measured" not in t
    assert oslayout.prefilter_exit(ENV, rec, o) is None and o.persistent == {P: "1"}     # not ours: left as it was


def test_accepted_and_restored():
    o = FakeOs()
    o.persistent[P] = "64"                      # a value on the domain before the run
    rec = oslayout.prefilter_apply(ENV, oslayout.prefilter_enter(ENV, o, apply=False), o)
    eff = oslayout.in_effect(ENV, o)
    assert rec["status"] == "set" and eff["value"] == "1" and o.persistent == {P: "1"}
    t = oslayout.prefilter_text(rec, eff)
    assert "requested 1, in effect 1 (persistent cluster setting, set by the benchmark" in t and "not measured" not in t
    ex = oslayout.prefilter_exit(ENV, rec, o)
    assert ex["restored"] == "64" and o.persistent == {P: "64"}        # the value captured before the run


def test_the_value_differs_from_the_request_and_the_run_goes_on():
    o = FakeOs()
    rec = oslayout.prefilter_apply(ENV, oslayout.prefilter_enter(ENV, o, apply=False), o)
    o.persistent[P] = "128"                     # changed on the domain between the PUT and the unit
    t = oslayout.prefilter_text(rec, oslayout.in_effect(ENV, o))
    assert "in effect 128" in t and "was not measured" in t


def test_set_after_the_load_before_the_first_other_os_step():
    p = cli.load_plan(str(ROOT / "plans" / "p1-nr1-daily-S.yaml"))[0]
    steps = build_steps(p, Selection(round_index=1))
    keys = [s.key for s in steps]
    at = conductor.prefilter_steps(steps)
    first = min(at, key=keys.index)
    assert keys.index(first) == keys.index("r1-TC-ING-01") + 1
    assert "r1-COMPAT" not in at and "r1-TC-ING-01" not in at and "r1-TC-SER-01" in at
    single = cli.load_plan(str(ROOT / "plans" / "p1-nr1-single-S.yaml"))[0]
    s2 = build_steps(single, Selection(round_index=1))
    assert min(conductor.prefilter_steps(s2), key=[s.key for s in s2].index) == next(
        s.key for s in s2 if "os" in s.systems)


def test_both_views_say_what_the_setting_does(tmp_path):
    import json
    from obench.report import logslayout
    run = tmp_path / "r"
    (run / "r1-TC-SER-01-os" / "a1").mkdir(parents=True)
    (run / "env.redacted.json").write_text(json.dumps(ENV))
    o = FakeOs(refuse_settings=True)
    rec = oslayout.prefilter_apply(ENV, oslayout.prefilter_enter(ENV, o, apply=False), o)
    (run / oslayout.RECORD).write_text(json.dumps({"enter": [rec]}))
    man = {"os_query_settings": oslayout.unit_record(rec, oslayout.in_effect(ENV, o))}
    (run / "r1-TC-SER-01-os" / "a1" / "manifest.json").write_text(json.dumps(man))
    r = logslayout.run_record(str(run))
    assert r["pre_filter_in_effect"][0]["value"] == "128" and r["pre_filter_in_effect"][0]["units"] == ["r1-TC-SER-01-os"]
    for concise in (False, True):
        h = logslayout.html({"r": r}, concise=concise)
        assert "requested 1, in effect 128 (engine default; the domain refused the setting, HTTP 401)" in h
        assert "was not measured" in h and "docs.opensearch.org/latest/api-reference/search-apis/search/" in h
        assert "not a documented fact" in h


def test_a_record_from_before_d316_names_its_source():
    """A run recorded before D-316 has no `source`: the text takes it from the record's read-back."""
    old = {"layout": "single", "requested": None, "status": "default", "effective": "128",
           "read": {"readable": True, "persistent": None, "transient": None, "default": "128"}}
    assert oslayout.prefilter_text(old) == "%s was 128 (engine default) for every unit." % P
