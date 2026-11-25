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
    assert t == ("Pre-filter threshold in effect 128 (engine default), read as %s before the run and before every "
                 "OpenSearch unit. The next-round document recommends 1 for the daily layout, but a domain owner "
                 "cannot set it on Amazon OpenSearch Service, so the runs use the domain's value (D-345)." % P)
    assert "requested" not in t and "not measured" not in t
    u = oslayout.unit_record(rec, eff)[P]
    assert u == {"status": "recorded", "effective": "128", "source": "default", "in_effect": eff}


def test_a_value_the_service_set_is_named_as_such():
    o = FakeOs()
    o.persistent[P] = "2"                       # set on the domain by the service, not by us
    rec = oslayout.prefilter_enter({}, o)       # the single layout reads it the same way
    assert rec["layout"] == "single" and rec["source"] == "persistent"
    t = oslayout.prefilter_text(rec, oslayout.in_effect({}, o))
    assert t.startswith("Pre-filter threshold in effect 2 (persistent cluster setting, set on the domain, not by the "
                        "benchmark)") and "default" not in t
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
        assert "Pre-filter threshold in effect 128 (engine default)" in h and "(D-345)" in h
        assert "The next-round document recommends 1 for the daily layout" in h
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


# ---- D-345 reconciliation: every sentence of an earlier run's record, as main gave it before D-345 (the texts below
# were produced by the code of D-300 and D-316, which set and cleared the value; nothing here sends a request)
D316_REFUSED = {"layout": "daily", "setting": P, "requested": 1, "status": "refused", "effective": "128",
                "source": "default", "put": {"http": 401, "accepted": False, "error": "{}"}}
D316_SET = {"layout": "daily", "setting": P, "requested": 1, "status": "set", "effective": "1", "source": "persistent",
            "put": {"http": 200, "accepted": True}, "applied_at": "2026-11-25T16:14:32Z"}
D316_PENDING = {"layout": "daily", "setting": P, "requested": 1, "status": "pending", "effective": "128",
                "source": "default"}
D300_CLEARED = {"layout": "single", "requested": None, "status": "cleared", "effective": "128",
                "read": {"readable": True, "persistent": None, "transient": None, "default": "128"}}
D300_NOT_CLEARED = {"layout": "single", "requested": None, "status": "not cleared", "effective": "4",
                    "source": "persistent", "put": {"http": 401, "error": "payload is not allowed"}}


def test_d316_records_keep_their_sentences():
    assert oslayout.prefilter_text(D316_REFUSED, {"value": "128", "source": "default"}) == (
        "%s: requested 1, in effect 128 (engine default; the domain refused the setting, HTTP 401). The requested "
        "configuration (pre-filter 1) was not measured: the daily layout's results here are with 128 in effect." % P)
    svc = oslayout.prefilter_text(D316_REFUSED, {"value": "1", "source": "persistent"})
    assert "in effect 1 (persistent cluster setting, set on the domain, not by the benchmark; the domain refused" in svc
    assert "not measured" not in svc
    assert oslayout.prefilter_text(D316_SET, {"value": "1", "source": "persistent"}) == (
        "%s: requested 1, in effect 1 (persistent cluster setting, set by the benchmark; the benchmark set it after the "
        "logs load, before the first timed unit, and restored the earlier value after the run)." % P)
    moved = oslayout.prefilter_text(D316_SET, {"value": "128", "source": "default"})       # changed before the unit
    assert "in effect 128" in moved and "was not measured" in moved
    assert "not set yet: no timed unit ran after the load" in oslayout.prefilter_text(D316_PENDING)


def test_d300_records_keep_their_sentences():
    assert oslayout.prefilter_text(D300_CLEARED) == (
        "%s was 128 (engine default) for every unit, after the benchmark cleared a persistent value." % P)
    assert oslayout.prefilter_text(D300_NOT_CLEARED) == (
        "%s could not be cleared before the run: payload is not allowed; in effect 4 (persistent cluster setting, set "
        "on the domain, not by the benchmark)." % P)
    for rec in (D316_REFUSED, D316_SET, D316_PENDING, D300_CLEARED, D300_NOT_CLEARED):
        assert oslayout.RECOMMENDED_TEXT not in oslayout.prefilter_text(rec)


def test_every_timed_os_unit_reads_the_value_back_and_a_load_unit_does_not(tmp_path, monkeypatch):
    """D-316 stays: before each non-load OS-OPT unit the conductor reads the value in effect with its source into the
    unit's manifest; a load unit carries the run's record only."""
    import os
    from obench import catalog
    from obench.backends import fake
    from obench.rundir import RunDir
    cat = catalog.load()
    plan, _ = cli.load_plan(str(ROOT / "plans" / "smoke-S.yaml"), cat)
    sel = Selection.from_args(only="TC-ING-01,TC-SER-01", query="Q7")
    rd = RunDir(str(tmp_path), "pf")
    os.makedirs(rd.path, exist_ok=True)
    c = conductor.Conductor(plan, cat, fake.fake_env(), rd, sel)
    steps = build_steps(plan, sel)
    rec = oslayout.prefilter_enter(ENV, FakeOs())
    reads = []

    def enter(self, steps):
        self._prefilter = {"env": ENV, "enter": rec}
        return rec

    def in_effect(env, http=None):
        reads.append(env)
        return {"value": "128", "source": "default", "at": "2026-11-25T00:00:00Z"}
    monkeypatch.setattr(conductor.Conductor, "prefilter_enter", enter)
    monkeypatch.setattr(oslayout, "in_effect", in_effect)
    c.execute(steps, report=False)
    seen = {}
    for u in sorted(os.listdir(rd.path)):
        attempts = sorted(os.listdir(os.path.join(rd.path, u))) if u.endswith("-os") else ()
        for a in attempts:
            m = os.path.join(rd.path, u, a, "manifest.json")
            if os.path.exists(m):
                seen[u] = json.loads(Path(m).read_text())["os_query_settings"][P]
    assert seen and any("TC-ING-01" in u for u in seen) and any("TC-SER-01" in u for u in seen)
    for u, q in seen.items():
        assert q["status"] == "recorded" and q["source"] == "default", u
        if "TC-ING-01" in u:
            assert "in_effect" not in q, u
        else:
            assert q["in_effect"] == {"value": "128", "source": "default", "at": "2026-11-25T00:00:00Z"}, u
    assert len(reads) == len([u for u in seen if "TC-ING-01" not in u])
