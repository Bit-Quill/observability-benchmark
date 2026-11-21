# SPDX-License-Identifier: Apache-2.0
"""C1: catalog, rendering, plans, selection and the dry run."""
import io
import os
import re

import pytest

from obench import catalog, cli, context, plan, render
from obench.backends import fake
from obench.select import Selection, build_steps, client_for

ROOT = catalog.REPO_ROOT
PLANS = os.path.join(ROOT, "plans")


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


def section7_ids():
    text = open(os.path.join(ROOT, "docs", "test-plan.md"), encoding="utf-8").read()
    sec = text.split("## 7. Test cases", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^\| (TC-[A-Z]+-\d+) \|", sec, re.M)


def load(name, cat):
    return plan.load(os.path.join(PLANS, name), cat, cli.executor_types())


def test_catalog_has_44_queries_with_both_texts(cat):
    ids = cat.ids()
    # D-127: Q44 is level 6; D-180: Q0, unscored, opens level 1
    assert ids == ["Q0"] + ["Q%d" % n for n in range(1, 33)] + ["Q44"] + ["Q%d" % n for n in range(33, 44)]
    assert [q for q in ids if cat.unscored(q)] == ["Q0"]
    # D-104: one level per query (levels 1-9 all used, in catalog order) and one or more known use cases each
    assert [cat.get(q).level for q in ids] == sorted(cat.get(q).level for q in ids)
    assert {cat.get(q).level for q in ids} == set(range(1, 10)) == set(cat.levels)
    assert all(cat.get(q).use_cases and set(cat.get(q).use_cases) <= set(cat.use_case_names) for q in ids)
    assert {u for q in ids for u in cat.get(q).use_cases} == set(cat.use_case_names)
    for q in ids:
        qq = cat.get(q)
        assert qq.text("os", "ppl") and qq.text("ch", "chsql"), q
        assert qq.equivalence.get("rule"), q
    assert sum(1 for q in ids if cat.get(q).text("os", "sql")) == 7
    assert len(cat.hash) == 64


def test_resolve_selectors(cat):
    assert cat.resolve("data:qlogs") == []            # D-140: the former qlogs queries read the logs index
    assert len(cat.resolve("data:logs")) == 31 and len(cat.resolve("data:spans")) == 13     # D-180: Q0 reads logs
    assert cat.resolve("cat:lvl9") == ["Q42", "Q43"] and "Q7" in cat.resolve("cat:dash")
    # source ids of archived runs take the categories of the query that runs their text; covered ids have none
    assert cat.categories_of("S1") == cat.categories_of("Q7") and cat.categories_of("QB8") == cat.categories_of("Q34")
    assert cat.categories_of("S9") == [] and cat.categories_of("QA1") == []           # covered by Q7, Q17
    assert cat.categories_of("S7") == [] and cat.categories_of("NOPE") == []
    assert cat.resolve("mix:M-SRE")[0] == "Q7"
    assert cat.resolve(["Q7", "Q7", "Q19"]) == ["Q7", "Q19"]
    with pytest.raises(KeyError):
        cat.resolve("NOPE")


@pytest.fixture(scope="module")
def ctx(cat):
    env = fake.fake_env()
    return lambda r=1: render.RenderContext(cat.params, context.pools(env, cat.params, "S"),
                                            context.targets_for(env, r, run_id="t1"))


def test_render_all_queries_all_purposes(cat, ctx):
    for r in (1, 2, 3):
        c = ctx(r)
        for qid in cat.ids():
            q = cat.get(qid)
            for purpose in ("hot", "val", "first_run", "cold"):
                for i in range(3):
                    lit = render.literals(q, r, i, purpose, c)
                    for (system, lang) in q.texts:
                        t = render.render(q, system, lang, lit)
                        assert "${" not in t, (qid, system, lang)
            assert "obench-" in render.render(q, "os", "ppl", render.literals(q, r, 0, "hot", c))


def test_rotation_is_deterministic_and_shared(cat, ctx):
    q = cat.get("Q10")
    a = [render.literals(q, 1, i, "hot", ctx(1)) for i in range(5)]
    b = [render.literals(q, 1, i, "hot", ctx(1)) for i in range(5)]
    assert a == b
    assert len({x["service"] for x in a}) > 1 and len({x["t1"] for x in a}) > 1
    c = [render.literals(q, 2, i, "hot", ctx(2)) for i in range(5)]
    assert [x["service"] for x in a] != [x["service"] for x in c]
    # the same literals go into both engines' texts
    ppl, chs = render.render(q, "os", "ppl", a[0]), render.render(q, "ch", "chsql", a[0])
    for v in (a[0]["service"], a[0]["t0"], a[0]["t1"]):
        assert v in ppl and v in chs


def test_reserved_literals_disjoint(cat, ctx):
    q = cat.get("Q10")
    hot = {render.literals(q, 1, i, "hot", ctx())["service"] for i in range(50)}
    first = {render.literals(q, 1, i, "first_run", ctx())["service"] for i in range(5)}
    cold = {render.literals(q, 1, i, "cold", ctx())["service"] for i in range(5)}
    assert not hot & first and not hot & cold and not first & cold


def test_window_math(cat, ctx):
    q = cat.get("Q18")
    lit = render.literals(q, 1, 0, "hot", ctx())
    assert lit["t1"] == "2026-01-08 00:00:00" and lit["t0"] == "2026-01-07 23:45:00"
    lit = render.literals(q, 1, 0, "hot", ctx(), window="7d")
    assert lit["t0"] == "2026-01-01 00:00:00"
    assert "macro" not in render.render(q, "ch", "chsql", lit)


def test_exact_reference():
    t = "SELECT quantile(0.99)(Duration) AS p, uniq(x), uniqExact(y) FROM t"
    assert render.exact_reference(t) == "SELECT quantileExact(0.99)(Duration) AS p, uniqExact(x), uniqExact(y) FROM t"
    assert render.needs_reference({"rule": "exact_set_keys", "metrics": {"a": "percentile"}})
    assert not render.needs_reference({"rule": "exact"})


def test_headline_plan_covers_section7(cat):
    p = load("headline-T0.yaml", cat)
    ids = section7_ids()
    assert len(ids) == 35          # D-94: TC-SER-04; D-119: TC-ING-02; D-140: TC-SER-05 and TC-CS-01..04 retired; D-185
    ids = [t for t in ids if t not in ("TC-CAL-02", "TC-SER-06")]   # D-181, D-185: in the P0 plans only (plans/p0-M.yaml)
    post = {t.id for t in load("throughput.yaml", cat).tests}     # D-71: run after the round's plan
    assert {"TC-CON-05", "TC-HOLD-01", "TC-PEAK-01"} <= post
    post |= {t.id for t in load("m-core-q-val12.yaml", cat).tests}  # D-81: TC-VAL-02 runs before the teardown
    assert "TC-VAL-02" in post
    post |= {t.id for t in load("ing02-M.yaml", cat).tests}       # D-119: optional post-plan
    assert "TC-ING-02" in post
    assert set(ids) <= {t.id for t in p.tests} | post
    assert p.rounds == 3 and p.tier == "M" and p.tuning == "T0"
    assert p.test("TC-SCL-02").optional
    assert p.test("TC-SOAK-01").rounds == [3] and p.test("TC-AA-01").rounds == [1]
    assert len(p.test("TC-SER-01").queries) == 43     # Q25 and Q36 are marked unsupported: not timed; Q0 unscored
    assert len(p.test("TC-AA-01").queries) == 20 and len(p.test("TC-SER-03").queries) == 12
    assert p.test("TC-SER-01").params["max_iter"] == 20


def test_smoke_and_t1_plans(cat):
    s = load("smoke-S.yaml", cat)
    ids = set(section7_ids()) - {"TC-CON-05", "TC-HOLD-01", "TC-PEAK-01", "TC-VAL-02",   # the D-71 and D-81 post-plans
                                 "TC-ING-02",                                             # D-119 post-plan
                                 "TC-CAL-02", "TC-SER-06"}                                # D-181, D-185: P0 plans only
    ids -= {"TC-CS-01", "TC-CS-02", "TC-CS-03", "TC-CS-04"}       # D-124: the addendum plan, on a kept stack
    assert ids - {t.id for t in s.tests} == {"TC-SCL-02"}
    assert s.rounds == 1 and s.tier == "S"
    assert all(t.rounds == [1] for t in s.tests)
    t1 = load("T1.yaml", cat)
    must = {"TC-VAL-01", "TC-ING-01", "TC-STO-01", "TC-SER-01", "TC-SER-02", "TC-CON-01", "TC-CON-02", "TC-CON-03",
            "TC-MIX-01", "TC-FRS-01", "TC-CON-04", "TC-DSH-01"}
    assert must <= {t.id for t in t1.tests} and t1.rounds == 2 and t1.tuning == "T1"
    assert "TC-SOAK-01" not in {t.id for t in t1.tests}
    assert s.hash != t1.hash


def test_full_s_plans_match_the_headline_plan_on_tier_s(cat):
    """full-S is the headline plan on tier S: same tests (less the tier L step), rounds and parameters, except the
    volume step, which loads tier XS; throughput-S is the throughput post-plan on tier S."""
    h, f = load("headline-T0.yaml", cat), load("full-S.yaml", cat)
    assert f.tier == "S" and f.rounds == h.rounds == 3 and f.halt_failed_units == h.halt_failed_units
    hb = {t.id: t for t in h.tests}
    assert [t.id for t in f.tests] == [t for t in hb if t != "TC-SCL-02"]
    for t in f.tests:
        if t.id != "TC-SCL-01":
            assert (t.rounds, t.queries, t.systems, t.params) == (hb[t.id].rounds, hb[t.id].queries,
                                                                  hb[t.id].systems, hb[t.id].params), t.id
    scl = f.test("TC-SCL-01")
    assert scl.params["load_tier"] == "XS" and scl.title == "Volume scaling XS to S"
    assert f.doc["defaults"] == h.doc["defaults"] and f.query_sets == h.query_sets
    assert f.test("TC-SOAK-01").rounds == [3] and f.test("TC-SER-03").rounds == [1, 2]
    th, ts = load("throughput.yaml", cat), load("throughput-S.yaml", cat)
    assert ts.tier == "S" and th.tier == "M"
    assert [(t.id, t.params) for t in ts.tests] == [(t.id, t.params) for t in th.tests]


def test_selection_single_query(cat):
    p = load("smoke-S.yaml", cat)
    steps = build_steps(p, Selection.from_args(only="TC-SER-01", query="Q12", system="os"))
    assert [s.key for s in steps] == ["r1-LOAD", "r1-TC-SER-01"]
    assert steps[1].units() == ["r1-TC-SER-01-os"] and steps[1].queries == ["Q12"]
    assert steps[0].prereq and steps[0].systems == ["os"]
    steps = build_steps(p, Selection.from_args(only="TC-SER-01", query="Q12", system="os", reuse_load=True))
    assert [s.key for s in steps] == ["r1-TC-SER-01"]
    full = build_steps(p, Selection())
    assert not any(s.prereq for s in full)
    phases = [s.test.phase for s in full]
    assert phases.index("load") < phases.index("validate") < phases.index("measure")
    with pytest.raises(KeyError):
        build_steps(p, Selection.from_args(only="TC-NOPE"))


def test_client_swap():
    env = {"clients": [{"name": "a"}, {"name": "b"}]}
    assert client_for(env, 1, "os") == "a" and client_for(env, 1, "ch") == "b"
    assert client_for(env, 2, "os") == "b" and client_for(env, 2, "ch") == "a"


def test_dry_run_renders_everything(cat, tmp_path):
    p = load("headline-T0.yaml", cat)
    buf = io.StringIO()
    out = cli.dry_run(p, cat, Selection(include_optional=True), fake.fake_env(), str(tmp_path), buf)
    assert len(out["texts"]) > 43 * 2 * 3
    assert os.path.exists(tmp_path / "plan.txt") and len(os.listdir(tmp_path / "queries")) == len(out["texts"])
    assert "TC-CAP-01" in buf.getvalue()


def test_cli_dry_run_and_plan(capsys, tmp_path):
    assert cli.main(["run", "--plan", os.path.join(PLANS, "smoke-S.yaml"), "--env", "fake", "--dry-run",
                     "--out", str(tmp_path)]) == 0
    assert cli.main(["plan", os.path.join(PLANS, "smoke-S.yaml"), "--only", "TC-SER-01", "--query", "Q12"]) == 0
    assert "r1-TC-SER-01-os" in capsys.readouterr().out
