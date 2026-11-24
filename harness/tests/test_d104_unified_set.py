# SPDX-License-Identifier: Apache-2.0
"""D-104: the unified query set, its categories (levels and use cases) in the reports, the `columns` and `max_rows`
rules, and the mixes, dashboards, alert templates and query sets mapped to the unified ids."""
import json
import os

import pytest

from obench import answers, catalog, cli, plan, rules
from obench.backends.base import Result
from obench.report import categories as CATS

PLANS = os.path.join(catalog.REPO_ROOT, "plans")


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


def test_sources_and_covers_name_each_source_query_once(cat):
    seen = {}
    for q in cat.scored_only(cat.ids()):          # D-180: the unscored Q0 has no source query
        m = cat.get(q).meta
        for s in [m["source"]] + list(m.get("covers") or []):
            assert s not in seen, (s, seen.get(s), q)
            seen[s] = q
    assert cat.aliases == seen
    # every query of the persona suites and the OTel set is run, covered or left out on purpose
    import yaml
    doc = yaml.safe_load(open(os.path.join(catalog.DEFAULT_DIR, "queries.yaml")))
    left_out = set(doc["excluded"])
    assert left_out == {"S7", "L5", "QB5", "QB6", "QB13", "L3"} and not left_out & set(seen)
    persona = {"%s%d" % (s, n) for s in "SAL" for n in range(1, 13)}
    otel = {"QA%d" % n for n in range(1, 13)} | {"QB%d" % n for n in range(1, 16)}
    assert (persona | otel) - left_out <= set(seen)


def test_levels_partition_and_use_cases_overlap(cat):
    ids = cat.ids()
    lv = {k: cat.in_category(ids, k) for k in cat.category_keys() if k.startswith("lvl")}
    assert sum(len(v) for v in lv.values()) == len(ids) and set().union(*map(set, lv.values())) == set(ids)
    uc = {k: cat.in_category(ids, k) for k in cat.use_case_names}
    assert sum(len(v) for v in uc.values()) > len(ids)          # a query counts in every use case it serves
    assert cat.category_label("lvl6").startswith("Level 6: Text search") and cat.category_label("dash") == \
        "Dashboard / alerting"
    assert CATS.keys() == cat.category_keys() and CATS.short("lvl3") == "level 3"


def test_category_scores_in_a_report(cat):
    ratios = {"Q7": 2.0, "Q11": 0.5, "Q19": 4.0}
    sc = CATS.scores(lambda ids: {"n": len(ids), "ids": ids}, list(ratios))
    assert sc["lvl2"]["ids"] == ["Q7"] and sc["lvl3"]["ids"] == ["Q11"] and sc["lvl5"]["ids"] == ["Q19"]
    assert set(sc["sre"]["ids"]) == {"Q7", "Q11"} and set(sc["apm"]["ids"]) == {"Q7", "Q11", "Q19"}
    assert "lvl9" not in sc                                      # a category without a scored query is left out


def test_archived_report_gets_categories_from_its_source_ids(tmp_path):
    from obench.report.campaign import run_summary
    run = tmp_path / "old"
    (run / "report").mkdir(parents=True)
    (run / "versions.lock.json").write_text(json.dumps({"plan": {"name": "m-core-q"}}))
    (run / "report" / "report.json").write_text(json.dumps({
        "suites": {"Q": {"geomean": 1.0}}, "overall": {"geomean": 1.0},
        "per_query": {"QB8": {"ratio": 4.0}, "QB12": {"ratio": 1.0}, "QA1": {"ratio": 7.0}, "QB13": {"ratio": 9.0}}}))
    s = run_summary(str(run))
    # QB8 runs as Q34 (level 7), QB12 as Q39 (level 8), both search / investigation; QA1 is only covered by Q17 (it
    # ran other work) and QB13 is left out of the set, so neither has a category
    assert s["categories"]["lvl7"] == {"geomean": pytest.approx(4.0), "n": 1}
    assert s["categories"]["search"] == {"geomean": pytest.approx(2.0), "n": 2}
    assert set(s["categories"]) == {"lvl7", "lvl8", "search"}


def test_columns_limit_the_row_comparison():
    eq = {"rule": "exact_set", "columns": ["row_id", "timestamp", "body"]}
    os_ = {"columns": ["row_id", "timestamp", "body", "log_attributes"], "rows": [[1, 20, "a", {"k": "x"}],
                                                                                   [2, 10, "b", {}]]}
    ch = {"columns": ["timestamp", "row_id", "log_attributes", "body"], "rows": [[20, 1, '{"k": "y"}', "a"],
                                                                                  [10, 2, "{}", "b"]]}
    v = rules.compare(eq, os_, ch)
    assert v["outcome"] == "match", v
    assert rules.compare(dict(eq, columns=None), os_, ch)["outcome"] == "mismatch"      # the maps differ
    bad = rules.compare(dict(eq, columns=["row_id", "trace_id"]), os_, ch)
    assert bad["outcome"] == "mismatch" and "trace_id" in bad["reason"]


def _res(n):
    return Result(status="ok", t_start_ns=0, t_end_ns=1, columns=["x"], rows=[[0]] * n, n_rows=n, n_bytes=0,
                  http_status=200)


def test_g13_accepts_a_head_of_max_rows_and_nothing_more(cat):
    q6 = cat.get("Q6")
    assert q6.meta["max_rows"] == 1000
    assert answers.g13(q6, q6.equivalence, _res(1000), _res(1000), 10000)["status"] == "pass"
    assert answers.g13(q6, q6.equivalence, _res(1001), _res(1000), 10000)["status"] == "fail"
    assert answers.g13(q6, q6.equivalence, _res(1000), _res(1000), 1000)["status"] == "fail"   # at the size limit
    q7 = cat.get("Q7")
    assert answers.g13(q7, q7.equivalence, _res(999), _res(999), 10000)["status"] == "pass"
    assert answers.g13(q7, q7.equivalence, _res(999), _res(1000), 10000)["status"] == "fail"


def test_mixes_dashboards_alerts_and_query_sets_name_catalog_queries(cat):
    for name, m in cat.mixes.items():
        assert m["weights"] and set(m["weights"]) <= set(cat.ids()), name
    # D-292: no query is unsupported, so Q25 and Q36 keep their catalog weights in M-Q and Q25 its alert template
    assert cat.mixes["M-Q"]["weights"]["Q25"] == 5.833 and cat.mixes["M-Q"]["weights"]["Q36"] == 2.143
    assert abs(sum(cat.mixes["M-Q"]["weights"].values()) - 95.714) < 1e-9
    assert cat.alerts["templates"]["window_only"] == ["Q17", "Q26", "Q25", "Q15"]
    for name in ("D-OPS", "D-APM"):
        assert set(cat.dashboards[name]) <= set(cat.ids()) and len(set(cat.dashboards[name])) == len(
            cat.dashboards[name])
    for v in cat.alerts["templates"].values():
        assert set(v) <= set(cat.ids())
    p = plan.load(os.path.join(PLANS, "headline-T0.yaml"), catalog.load(), cli.executor_types())
    sizes = {"aa20": 20, "cold12": 12, "win8": 8, "cal_cross": 3, "heavy": 3, "limits": 5}
    for name, n in sizes.items():
        ids = p.query_sets[name]
        assert len(ids) == n == len(set(ids)), name
    # the M-Q mix is the OTel-set mix: each of its queries runs or covers a QA/QB query
    for q in cat.mixes["M-Q"]["weights"]:
        m = cat.get(q).meta
        assert any(s[:2] in ("QA", "QB") for s in [m["source"]] + list(m.get("covers") or [])), q


def test_no_query_reads_a_qlogs_layout(cat):
    # D-140: the nine queries of the OTel logs set read the logs index of every system; G-18's text pins are retired
    assert cat.resolve("data:qlogs") == []
    import importlib.util
    assert importlib.util.find_spec("obench.qualify.g18") is None
