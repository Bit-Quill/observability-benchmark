# SPDX-License-Identifier: Apache-2.0
import re
import shutil

from obench.env import REPO
from obench.qualify.e10 import exactify, literals, load_catalog, mark_catalog, needs_ref, render, render_eq

POOLS = {"services_top": ["cart"], "fulltext_terms": ["zorblat"], "phrases": ["failed charge"],
         "trace_ids_by_window_offset": {"0d": ["abc"]}, "versions": ["1.0"],
         "pods_alive": [{"value": "cart-1", "from": "2026-01-01 00:00:00", "to": "2026-01-08 00:00:00"}],
         "error_services": [{"value": "load-generator", "from": "2026-01-01 00:00:00", "to": "2026-01-08 00:00:00"}],
         "error_span_services": [{"value": "load-generator", "from": "2026-01-01 00:00:00",
                                  "to": "2026-01-08 00:00:00"}],
         "frontend_routes": ["/api/cart"], "like_fragments": ["timeout"], "regexes": ["timeout|refused"]}
NAMES = {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1", "os_qlogs": "obench-qlogs-r1",
         "ch_database": "obench_r1"}


def test_every_query_renders_on_every_engine():
    params, qs = load_catalog()
    assert len(qs) == 45 and len({q["id"] for q in qs}) == 45      # 44 scored and Q0 (D-180)
    assert {q["level"] for q in qs} == set(range(1, 10)) and all(q["use_cases"] for q in qs)
    for q in qs:
        vals = {**literals(params, POOLS, q), **NAMES}
        for key in ("ppl", "clickhouse_sql", "opensearch_sql"):
            if q.get(key):
                t = render(q[key], q["macros"], vals)
                assert "${" not in t, (q["id"], key)
        eq = render_eq(q["equivalence"], vals)
        assert "${" not in str(eq)


def test_window_literals():
    params, qs = load_catalog()
    q = next(q for q in qs if q["id"] == "Q7")         # 1 h window
    vals = literals(params, POOLS, q)
    assert vals["t1"] == "2026-01-08 00:00:00" and vals["t0"] == "2026-01-07 23:00:00"
    q = next(q for q in qs if q["id"] == "Q18")        # 15 min window
    assert literals(params, POOLS, q, i=1)["t1"] == "2026-01-07 23:45:00"


def test_exactify_and_ref_need():
    assert exactify("SELECT quantile(0.99)(Duration), uniq(x), quantiles(0.5)(y)") == \
        "SELECT quantileExact(0.99)(Duration), uniqExact(x), quantilesExact(0.5)(y)"
    assert needs_ref({"rule": "distinct"}) and needs_ref({"rule": "exact_set_keys", "metrics": {"p": "percentile"}})
    assert not needs_ref({"rule": "exact"})


def test_mark_catalog(tmp_path):
    cat = tmp_path / "catalog"
    shutil.copytree(REPO / "queries" / "catalog", cat)
    cmp = tmp_path / "compare.json"
    cmp.write_text('[{"id": "Q7", "verified": true}, {"id": "Q18", "verified": false}]')
    ch = mark_catalog(str(cmp), cat)
    assert ch == {"Q7": "verified", "Q18": "provisional"}
    s = (cat / "queries.yaml").read_text()
    blk = s[s.index("- id: Q7\n"):s.index("- id: Q8\n")]
    assert re.search(r"\n    params: \[window\]\n    translation: verified\n", blk)
    blk = s[s.index("- id: Q18\n"):s.index("- id: Q19\n")]
    assert "translation: provisional" in blk and "translation: verified" not in blk
    import yaml
    for f in cat.glob("*.yaml"):
        yaml.safe_load(f.read_text())
