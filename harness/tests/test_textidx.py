# SPDX-License-Identifier: Apache-2.0
"""G-19 (D-88): the CH text index check before timed full-text queries, on synthetic EXPLAIN output."""
import os
from types import SimpleNamespace

import pytest

from obench import catalog, gates, textidx
from obench.backends import fake
from obench.backends.base import Result

USED = """Expression
  Filter
    Filter column: and(Timestamp >= '2026-01-07 23:00:00', __text_index_idx_lower_body_hasToken_0a1b2c)
    ReadFromMergeTree (db.otel_logs_local)
      Indexes:
        Skip
          Name: idx_lower_body
          Description: text GRANULARITY 100000000
          Condition: (mode: All; tokens: ["obterm01"])
          Parts: 1/7
          Granules: 3/1222"""
# the index is listed but answers nothing: the predicate stays a full scan (ILIKE without the dictionary scan)
LISTED_ONLY = """Expression
  Filter
    Filter column: and(Timestamp >= '2026-01-07 23:00:00', Body ILIKE '%frag01%')
    ReadFromMergeTree (db.otel_logs_local)
      Indexes:
        Skip
          Name: idx_lower_body
          Condition: (mode: All; tokens: [])
          Granules: 1222/1222"""


class Stub:
    def __init__(self, plan_for):
        self.plan_for, self.seen = plan_for, []

    def explain(self, text, options=""):
        self.seen.append((options, text))
        plan = self.plan_for(text)
        return Result(status="ok", t_start_ns=0, t_end_ns=1, columns=["explain"], rows=[[x] for x in plan.split("\n")],
                      n_rows=plan.count("\n") + 1, n_bytes=len(plan), http_status=200)


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


@pytest.fixture(scope="module")
def rc(cat):
    from obench import context, render
    env = fake.fake_env()
    return render.RenderContext(cat.params, context.pools(env, cat.params, "S"), context.targets_for(env, 1, run_id="t1"))


def test_markers():
    assert textidx.uses_index(USED) and not textidx.uses_index(LISTED_ONLY) and not textidx.uses_index("")


def test_catalog_full_text_queries_filter_on_the_index_expression(cat):
    ft = sorted(q for q in cat.ids() if textidx.is_fulltext(cat.get(q).text("ch", "chsql")))
    # D-293: Q30 and Q32 filter with Body ILIKE, which reads no text index, so G-19 does not check them
    assert ft == ["Q26", "Q27", "Q28", "Q29", "Q44"]
    # an exclusion (Q37) is not a full-text filter the index can answer: it must not name the index expression
    assert "lower(Body)" not in cat.get("Q37").text("ch", "chsql")
    for q in cat.ids():
        t = cat.get(q).text("ch", "chsql") or ""
        assert "hasTokenCaseInsensitive" not in t, q
        assert ("Body ILIKE" in t) == (q in ("Q30", "Q32")), q          # D-293: the only ILIKE texts
        if "positionCaseInsensitive(Body" in t:
            # Q25: inside countIf over the whole window; Q37: an exclusion. No index can narrow either
            assert q in ("Q25", "Q37"), q


def test_check_passes_for_every_pool_value_and_explains_the_local_table(cat, rc):
    be = Stub(lambda text: USED)
    doc = textidx.check(be, cat, ["Q7", "Q26", "Q28", "Q31"], rc)
    assert doc["status"] == "pass"
    assert {r["query"] for r in doc["checked"]} == {"Q26", "Q28"}           # Q7 and Q31 have no lower(Body) predicate
    terms = {r["literals"]["term"] for r in doc["checked"] if r["query"] == "Q26"}
    assert len(terms) == len(rc.pools.lists("term")["hot"]) + 2             # rotation plus first-run and cold values
    assert all(o == "indexes = 1" and "otel_logs_local" in t and "FROM otel_logs " not in t for o, t in be.seen)


def test_check_fails_naming_query_and_literal(cat, rc):
    be = Stub(lambda text: LISTED_ONLY if "hasPhrase" in text else USED)
    doc = textidx.check(be, cat, ["Q26", "Q28"], rc)
    assert doc["status"] == "fail" and doc["detail"].startswith("text index idx_lower_body not used: Q28 {'phrase': ")
    assert all(r["used"] for r in doc["checked"] if r["query"] == "Q26")


def test_q30_q32_are_not_checked_and_every_other_text_still_is(cat, rc):
    """D-293: the Body ILIKE texts of Q30 and Q32 are not G-19 texts (a plan that reads no text index is right for
    them); the other full-text queries of every timed set are still checked for every pool value."""
    be = Stub(lambda text: LISTED_ONLY)
    doc = textidx.check(be, cat, ["Q30", "Q32"], rc)
    assert doc["status"] == "skip" and not doc["checked"] and not be.seen
    be = Stub(lambda text: USED)
    doc = textidx.check(be, cat, list(cat.ids()), rc)
    assert doc["status"] == "pass"
    assert {r["query"] for r in doc["checked"]} == {"Q26", "Q27", "Q28", "Q29", "Q44"}
    for system in ("ch", "cs"):
        for q in ("Q30", "Q32"):
            assert not textidx.is_fulltext(cat.get(q).text(system, "chsql"))


def test_require_raises_and_writes_evidence_g19_fails(cat, tmp_path):
    env = dict(fake.fake_env(), fake={"text_index_unused": True})
    step = SimpleNamespace(test=SimpleNamespace(type="serial"), queries=["Q7", "Q26"])
    plan = SimpleNamespace(tier="S")
    with pytest.raises(textidx.TextIndexNotUsed, match=r"G-19 \(D-88\): text index idx_lower_body not used: Q26"):
        textidx.require(env, plan, cat, step, 1, str(tmp_path))
    g = [r for r in gates.evaluate(str(tmp_path), {"type": "serial"}) if r["gate"] == "G-19"]
    assert g and g[0]["status"] == "fail" and g[0]["blocking"]
    # the fake's default plan reads the index; untimed units and units without full-text queries are not checked
    assert textidx.require(fake.fake_env(), plan, cat, step, 1, str(tmp_path / "ok"))["status"] == "pass"
    assert textidx.require(env, plan, cat, SimpleNamespace(test=SimpleNamespace(type="validate"), queries=["Q26"]), 1,
                           str(tmp_path / "v")) is None
    assert textidx.require(env, plan, cat, SimpleNamespace(test=SimpleNamespace(type="serial"), queries=["Q7"]), 1,
                           str(tmp_path / "n")) is None
    assert not os.path.exists(tmp_path / "n" / textidx.FILE)


def test_g19_on_a_scaling_unit_runs_after_its_own_load(tmp_path, monkeypatch):
    """TC-SCL-01 loads its own targets inside the unit: the conductor does not run the G-19 text-index check on the
    round's targets before it (they do not exist yet on a fresh stack); the unit checks its own after the load."""
    from obench import cli, conductor
    from obench.rundir import RunDir
    from obench.select import Selection
    calls, orig = [], textidx.require

    def spy(env, plan, cat, step, round_no, ad, suffix=None, tier=None, **kw):
        calls.append((step.key, suffix, tier))
        return orig(env, plan, cat, step, round_no, ad, suffix=suffix, tier=tier, **kw)
    monkeypatch.setattr(textidx, "require", spy)
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), cat)
    res = conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-SCL-01"), runs, run_id="g19s")
    rd = RunDir(runs, "g19s")
    units = {u: rd.attempts(u)[-1]["status"] for u in ("r1-TC-SCL-01-os", "r1-TC-SCL-01-cs")}
    assert units == {"r1-TC-SCL-01-os": "done", "r1-TC-SCL-01-cs": "done"}, (units, res.get("state"))
    assert calls and all(s is not None for _, s, _ in calls), calls        # never on the round's targets
    assert os.path.exists(rd.p("r1-TC-SCL-01-cs", "a1", "compat", "g19-text-index.json"))
