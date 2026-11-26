# SPDX-License-Identifier: Apache-2.0
"""D-307: the W2 query catalog (queries/w2/): 19 scored queries in the catalog format with answer rules, rendered from
the pools of a generated W2 dataset; D-365: W01-W19 have no time predicate and their unscored companions W01R-W19R
carry today's whole-range window, which holds the whole data range and never repeats a text; paired pool elements
give two literals; the fake backend answers both systems' texts and the answer rules agree. The W1 catalog is
unchanged."""
import json
import os
import re
import sys

import pytest

from obench import catalog, render, rules
from obench.answers import fetch_text, query_id
from obench.backends.fake import FakeBackend
from obench.context import query_ranks

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))
W2_DIR = os.path.join(catalog.REPO_ROOT, "queries", "w2")
TARGETS = {"os_w2": "obench-w2-r1", "clickhouse_database": "obench_r1_w2"}


@pytest.fixture(scope="module")
def cat():
    return catalog.load(W2_DIR)


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from obgen import w2
    d = str(tmp_path_factory.mktemp("w2cat"))
    man, pools, _ = w2.generate(d, "XS", 42, 1, {"rows": 200000, "rows_per_file": 200000, "replica_scale": 1.0})
    t = pa.concat_tables([pq.read_table(os.path.join(d, f["path"])) for f in man["files"]])
    cols = t.drop(["timestamp"]).to_pydict()
    cols["_tokens"] = [set(w2.split_by_non_alpha(m)) for m in cols["message"]]
    return d, man, cols


@pytest.fixture(scope="module")
def ctx(cat, data):
    pools = render.Pools.from_file(cat.params["pools"], os.path.join(data[0], "pools.json"))
    return render.RenderContext(params=cat.params, pools=pools, targets=TARGETS, ranks=query_ranks(cat))


SCORED = ["W%02d" % i for i in range(1, 20)]
COMPANIONS = [q + "R" for q in SCORED]


def test_nineteen_queries_with_rules_and_categories(cat):
    assert cat.ids() == SCORED + COMPANIONS
    rules_ = [cat.get(q).equivalence["rule"] for q in SCORED]
    assert rules_ == ["exact"] * 8 + ["exact_set_keys", "topn_ties", "exact_set_keys"] + ["sorted_prefix"] * 8
    for q in cat.ids():
        v = cat.get(q)
        assert v.data == "w2" and v.window == "all" and v.level and v.use_cases
        assert v.text("os", "ppl") and v.text("ch", "chsql") and v.scored is (q in SCORED)
        assert "${os_w2}" in v.text("os", "ppl") and "FROM w2_logs" in v.text("ch", "chsql")
    for a, b in zip(range(1, 9), range(12, 20)):       # each row fetch has the predicate of its count
        pa_, pb = cat.get("W%02d" % a), cat.get("W%02d" % b)
        assert pa_.params == pb.params
        assert pa_.text("ch", "chsql").split(" WHERE ", 1)[1].strip() in pb.text("ch", "chsql")
        ra, rb = cat.get("W%02dR" % a), cat.get("W%02dR" % b)
        assert ra.text("ch", "chsql").split(" AND ", 2)[2].strip() in rb.text("ch", "chsql")


def test_w1_catalog_unchanged():
    c = catalog.load()
    assert not [q for q in c.queries if q.startswith("W")] and len(c.ids()) == 45
    assert all(os.path.dirname(f) == catalog.DEFAULT_DIR for f in c.files)


def _render_all(cat, ctx, block="TC-VAL-01", n=8):
    out = []
    for q in cat.ids():
        v = cat.get(q)
        for i in range(n):
            lit = render.literals(v, 1, i, "val", ctx, block=block)
            out.append((v, i, lit, {k: render.render(v, *k, lit) for k in v.texts}))
    return out


TS_CMP = re.compile(r"timestamp\s*[<>]=?|'\d{4}-\d\d-\d\d \d\d:\d\d:\d\d'")


def test_scored_texts_have_no_time_predicate(cat, ctx):
    """D-365: no text of W01-W19 compares the timestamp or carries a time literal, on either system."""
    for v, i, lit, texts in _render_all(cat, ctx):
        if v.id not in SCORED:
            continue
        for k, t in list(texts.items()) + [(k, v.texts[k]) for k in v.texts]:
            assert not TS_CMP.search(t) and "${t0}" not in t and "${t1}" not in t, (v.id, k, t)


def test_every_companion_window_holds_the_whole_range(cat, ctx, data):
    man = data[1]
    lo, hi = man["window"]["start_ns"] // 10**9, man["window"]["end_ns"] // 10**9
    seen = set()
    for v, i, lit, texts in _render_all(cat, ctx):
        assert all("${" not in t for t in texts.values()), v.id
        if v.id in SCORED:
            continue
        t0, t1 = render.parse_ts(lit["t0"]), render.parse_ts(lit["t1"])
        assert t0 <= lo and t1 > hi, (v.id, lit["t0"], lit["t1"])
        for t in texts.values():
            assert "'%s'" % lit["t0"] in t and "'%s'" % lit["t1"] in t
        key = (v.id, texts[("os", "ppl")])
        assert key not in seen, "D-94: a text repeats"
        seen.add(key)


def test_both_systems_get_the_same_literals_and_pairs_split(cat, ctx):
    for v, i, lit, texts in _render_all(cat, ctx, n=4):
        for p in v.params:
            names = (cat.params["pools"].get(p) or {}).get("parts") or ([p] if p != "window" else [])
            for nm in names:
                assert "'%s'" % lit[nm] in texts[("os", "ppl")] and "'%s'" % lit[nm] in texts[("ch", "chsql")], (v.id, nm)
    lit = render.literals(cat.get("W05"), 1, 0, "val", ctx, block="TC-VAL-01")
    assert lit["ct_container"] and re.fullmatch(r"[0-9a-f]{32}", lit["ct_trace"])
    bad = render.Pools(cat.params["pools"], {"container_trace": [{"value": "app"}] * 5})
    with pytest.raises(render.RenderError):
        render.literals(cat.get("W05"), 1, 0, "val", render.RenderContext(cat.params, bad, TARGETS,
                                                                          ranks=query_ranks(cat)), block="TC-VAL-01")


def _count(data, v, lit):
    """The expected answer of a count query, computed from the generated rows with the token model."""
    d = data[2]
    n = len(d["message"])

    def has(i, t):
        return t in d["_tokens"][i]
    f = {"W01": lambda i: d["trace_id"][i] == lit.get("trace_id"),
         "W02": lambda i: d["span_id"][i] == lit.get("span_id"),
         "W03": lambda i: has(i, lit.get("rare")),
         "W05": lambda i: d["container"][i] == lit.get("ct_container") and d["trace_id"][i] == lit.get("ct_trace"),
         "W06": lambda i: d["container"][i] == lit.get("cr_container") and has(i, lit.get("cr_rare")),
         "W07": lambda i: has(i, lit.get("pair_common")) and has(i, lit.get("pair_rare")),
         "W08": lambda i: d["pod"][i] == lit.get("pod")}[v.id]
    return sum(1 for i in range(n) if f(i))


def test_no_literal_set_is_empty(cat, ctx, data):
    """G-20 by construction: every indexed count of every TC-VAL-02 literal set has rows (W04, the common token,
    matches a large share of the rows)."""
    for q in ("W01", "W02", "W03", "W05", "W06", "W07", "W08"):
        v = cat.get(q)
        for i in range(0, 16, 3):
            lit = render.literals(v, 1, i, "val", ctx, block="TC-VAL-02")
            assert _count(data, v, lit) > 0, (q, i, lit)
    lit = render.literals(cat.get("W01"), 1, 0, "val", ctx, block="TC-VAL-01")
    pool = {p["value"]: p["rows"] for p in json.load(open(os.path.join(data[0], "pools.json")))["trace_ids"]}
    assert _count(data, cat.get("W01"), lit) == pool[lit["trace_id"]] >= 2           # D-348: the trace's own size


def test_fake_backend_answers_agree_under_each_rule(cat, ctx):
    env = {"_catalog": cat, "clock": "virtual"}
    be = {"os": FakeBackend(env, "os", "ppl"), "cs": FakeBackend(env, "cs", "chsql")}
    for v, i, lit, texts in _render_all(cat, ctx, n=2):
        lk = render.literal_key(lit)
        ans = {}
        for s, k in (("os", ("os", "ppl")), ("cs", ("ch", "chsql"))):
            r = be[s].execute(texts[k], timeout_s=60, query_id=query_id("u", v.id, "val", lk, i))
            assert r.ok, (v.id, s, r.error)
            ans[s] = {"columns": r.columns, "rows": r.rows}
        ref = pred = None
        if v.equivalence["rule"] == "sorted_prefix":
            r = be["cs"].execute("count", timeout_s=60, query_id=query_id("u", v.id, "count", lk, i))
            pred = {"count": r.rows[0][0], "fetched": {}}
            for name, s in (("os", "os"), ("ch", "cs")):      # the predicate rows, as obench.answers fetches them
                a = ans[s]
                txt = fetch_text(texts[("ch", "chsql")], a["columns"], a["rows"])
                f = be["cs"].execute(txt, timeout_s=60, query_id=query_id("u", v.id, "pred", lk, i))
                pred["fetched"][name] = {"columns": f.columns, "rows": f.rows}
        out = rules.compare(v.equivalence, ans["os"], ans["cs"], ref, pred)
        assert out["outcome"] == "match", (v.id, out)
