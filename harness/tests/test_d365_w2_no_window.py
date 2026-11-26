# SPDX-License-Identifier: Apache-2.0
"""D-365: W01-W19 run without the always-true time window; W01R-W19R are their unscored companions with the
whole-range window (today's texts); the scored ids, their D-94 ranks and the A/A set are unchanged; a W2 round halts
before its first step after the load when a result or filter cache that could answer a repeated text is on."""
import json
import os
import re
import types

import pytest
import yaml

from obench import caches, catalog, cli, conductor
from obench.context import query_ranks
from obench.select import Selection
from test_d310_w2_plans import ROOT, _env as w2_env
from test_d317_caches import CacheOs, FakeCh, _env as cache_env

SCORED = ["W%02d" % i for i in range(1, 20)]
COMP = [q + "R" for q in SCORED]
PPL_WIN = "timestamp >= '${t0}' and timestamp < '${t1}'"
SQL_WIN = "timestamp >= '${t0}' AND timestamp < '${t1}'"


@pytest.fixture(scope="module")
def cat():
    return catalog.load_for("w2")


def _strip(t):
    """A companion text with its window removed, as D-365 removed it from W01-W19."""
    t = t.replace("where %s and " % PPL_WIN, "where ").replace("WHERE %s AND " % SQL_WIN, "WHERE ")
    return t.replace("| where %s | " % PPL_WIN, "| ").replace(" WHERE %s" % SQL_WIN, "")


def test_scored_texts_are_the_companions_without_the_window(cat):
    for q, r in zip(SCORED, COMP):
        v, c = cat.get(q), cat.get(r)
        assert set(v.texts) == set(c.texts) and v.texts, q
        for k in v.texts:
            assert "${t0}" in c.texts[k] and "${t1}" in c.texts[k], (r, k)        # today's whole-range window
            assert "${t0}" not in v.texts[k] and not re.search(r"timestamp\s*[<>]", v.texts[k]), (q, k)
            assert _strip(c.texts[k]) == v.texts[k], (q, k)
        for f in ("params", "window", "equivalence", "level", "use_cases", "data"):
            assert getattr(v, f) == getattr(c, f), (q, f)
        assert v.window == "all" and "window" in v.params        # the render needs a window spec for every query
        assert v.meta.get("selectivity") == c.meta.get("selectivity")
    assert "answered from the index on both systems" in cat.get("W04").meta["intent"]
    assert cat.get("W10").equivalence["note"].startswith("16 namespaces")


def test_companions_are_unscored_and_ranked_last(cat):
    reason = ("W01-W19 with the whole-range time window a log UI sends; reports the cost of the range on each engine, "
              "not in the W2 headline")
    for r in COMP:
        assert cat.get(r).scored is False and cat.unscored(r) == reason, r
    assert cat.scored_only(cat.ids()) == SCORED
    from obench.report import categories
    assert categories.unscored("W01R") == reason and categories.unscored("W01") == "" and categories.unscored("Q0")
    ranks = query_ranks(cat)
    assert [ranks[q] for q in SCORED] == list(range(19))          # D-94: the scored executions do not move
    assert [ranks[r] for r in COMP] == list(range(19, 38))


def test_the_w2_plans_run_the_companions_and_aa_keeps_the_scored_set():
    for tier in ("XS", "S", "M"):
        p, _ = cli.load_plan(os.path.join(ROOT, "plans", "w2-%s.yaml" % tier))
        assert p.query_sets["aa19"] == SCORED and p.test("TC-AA-01").queries == SCORED
        for tid in ("TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04"):
            assert p.test(tid).queries == SCORED + COMP, (tier, tid)


def test_params_keep_the_window_and_the_blocks():
    doc = yaml.safe_load(open(os.path.join(catalog.W2_DIR, "params.yaml")))
    assert doc["windows"] == {"all": {"length": "9d", "offsets": ["0d"], "shift_max_s": 43200}}
    slots = sum(doc["unique_texts"]["blocks"].values())
    assert 38 * slots < 43200                     # every companion execution gets its own window end


# ------------------------------------------------------------------ the cache precondition
def _rec(off=(("index.queries.cache.enabled", "index.requests.cache.enable")), qs=None, session_qc="0"):
    e = cache_env(False)
    e["workload"] = "w2"
    ix = caches.os_indices(e)[0][0]
    ch = caches.ch_capture({}, FakeCh())
    ch["settings"]["use_query_cache"]["value"] = session_qc
    return ix, {"os_policy": "off", "os": caches.os_capture(e, CacheOs(off={(ix, k) for k in off})),
                "ch_query_settings": {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}
                if qs is None else qs, "ch": ch}


def test_both_caches_off_pass():
    ix, rec = _rec()
    assert ix.startswith("obench-w2-") and caches.w2_problems(rec) == []
    assert caches.w2_problems(dict(rec, ch_query_settings={"use_query_condition_cache": "0"})) == []


@pytest.mark.parametrize("on", caches.OS_KEYS)
def test_an_os_cache_on_fails_with_its_name(on):
    ix, rec = _rec(off=[k for k in caches.OS_KEYS if k != on])
    assert caches.w2_problems(rec) == ["%s %s=true (engine default)" % (ix, on)]


def test_clickhouse_caches_on_fail_with_their_names():
    _, rec = _rec(qs={"enable_filesystem_cache": 0})
    assert caches.w2_problems(rec) == ["ClickHouse use_query_condition_cache=not set (the run's ch_query_settings "
                                       "must send 0, D-323)"]
    _, rec = _rec(qs={"use_query_condition_cache": 1})
    assert caches.w2_problems(rec)[0].startswith("ClickHouse use_query_condition_cache=1 ")
    _, rec = _rec(qs={"use_query_condition_cache": 0, "use_query_cache": 1})
    assert caches.w2_problems(rec) == ["ClickHouse use_query_cache=1 (the run's ch_query_settings)"]
    _, rec = _rec(session_qc="1")
    assert caches.w2_problems(rec) == ["ClickHouse use_query_cache=1 (session value)"]
    _, rec = _rec()
    assert caches.w2_problems(dict(rec, os={}, os_error="URLError: x"))[0].startswith(
        "OS-OPT W2 index caches not readable (URLError")


class _Run:
    def __init__(self, d):
        self.d, self.events = d, []

    def p(self, n):
        return str(self.d / n)

    def event(self, *a, **k):
        self.events.append((a, k))


def _self(tmp_path, workload):
    s = types.SimpleNamespace(env={"workload": workload} if workload else {}, run=_Run(tmp_path),
                              _caches_at={"r1-TC-STO-01"})
    s.lane_env = lambda system, rnd: {}
    return s


def test_the_conductor_halts_a_w2_round_and_leaves_w1_alone(tmp_path, monkeypatch):
    ix, bad = _rec(off=["index.queries.cache.enabled"])
    monkeypatch.setattr(caches, "capture", lambda a, b: json.loads(json.dumps(bad)))
    step = types.SimpleNamespace(key="r1-TC-STO-01", round=1)
    w1 = _self(tmp_path, None)
    assert conductor.Conductor.caches_before(w1, step) is None                  # a W1 round: recorded, no check
    assert "w2_refused" not in json.loads((tmp_path / caches.FILE).read_text())
    s = _self(tmp_path, "w2")
    why = conductor.Conductor.caches_before(s, step)
    assert why.startswith("D-365: ") and "%s index.requests.cache.enable=true (engine default)" % ix in why
    assert json.loads((tmp_path / caches.FILE).read_text())["w2_refused"]
    assert conductor.Conductor.caches_steps(types.SimpleNamespace(env={}, run=s.run), []) == set()   # read again
    _, good = _rec()
    monkeypatch.setattr(caches, "capture", lambda a, b: json.loads(json.dumps(good)))
    assert conductor.Conductor.caches_before(_self(tmp_path, "w2"), step) is None
    assert conductor.Conductor.caches_steps(types.SimpleNamespace(env={}, run=s.run), []) is None    # read once


def test_a_w2_run_stops_before_the_step_after_its_load_and_resumes(tmp_path, monkeypatch):
    """End to end on the fake backend: a request cache on halts the run after TC-ING-01, before TC-STO-01 and every
    timed unit; with both caches off the resume runs the rest, W01R-W19R included, reported unscored."""
    os.environ["OBENCH_BOOT"] = "200"
    orig = conductor.Conductor.caches_steps
    monkeypatch.setattr(conductor.Conductor, "caches_steps",
                        lambda self, steps: orig(types.SimpleNamespace(env={}, run=self.run), steps))
    _, bad = _rec(off=["index.queries.cache.enabled"])
    _, good = _rec()
    holder = {"rec": bad}
    monkeypatch.setattr(caches, "capture", lambda a, b: json.loads(json.dumps(holder["rec"])))
    p, cat = cli.load_plan(os.path.join(ROOT, "plans", "w2-S.yaml"))
    only = "TC-ING-01,TC-STO-01,TC-VAL-01,TC-SER-01"
    r = conductor.run(p, cat, w2_env(), Selection.from_args(only=only), str(tmp_path), run_id="w2c")
    assert r["state"] == "preflight_failed" and "index.requests.cache.enable=true" in r["halted"]["reason"]
    st = json.loads((tmp_path / "w2c" / "state.json").read_text())
    assert r["halted"]["before"] == "r1-TC-STO-01"
    assert {x["key"]: x["status"] for x in st["steps"]}["r1-TC-ING-01"] == "done"
    assert [x["status"] for x in st["steps"] if x["key"] != "r1-TC-ING-01"] == ["pending"] * 3
    holder["rec"] = good
    p, cat = cli.load_plan(os.path.join(ROOT, "plans", "w2-S.yaml"))
    r = conductor.run(p, cat, w2_env(), Selection.from_args(only=only), str(tmp_path), run_id="w2c", resume=True)
    assert r["state"] in ("archived", "reported"), r.get("halted")
    assert "w2_refused" not in json.loads((tmp_path / "w2c" / caches.FILE).read_text())
    rep = json.loads((tmp_path / "w2c" / "report" / "report.json").read_text())
    assert rep["overall"]["n"] == 19 and set(COMP) <= set(rep["per_query"])      # timed, listed, not in the score
    h = (tmp_path / "w2c" / "report" / "index.html").read_text()
    assert ">unscored</span>" in h and "W19R" in h
