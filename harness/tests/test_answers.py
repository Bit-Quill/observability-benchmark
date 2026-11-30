# SPDX-License-Identifier: Apache-2.0
"""Answer comparison and its rules, the query texts each engine runs, the answer check and the data and row
checks that decide which queries are scored."""
import copy
import json
import os
import re
from pathlib import Path

import pytest

from obench import answers, catalog, cli, conductor, datacheck, oslayout, osspans, render, rowcheck
from obench.backends import fake
from obench.backends.base import Result
from obench.catalog import REPO_ROOT
from obench.context import render_context
from obench.loaders import os_bulk, pools as P
from obench.qualify import invariants
from obench.qualify.compare import compare, degenerate, norm, strip_limit
from obench.qualify.e10 import literals, load_catalog, render as render_e10, render_eq
from obench.report import build, concise, readings, textcheck
from obench.report.envinfo import template_diff
from obench.select import Selection


def _entry(qid, rows, lk):
    ok = {"status": "ok", "n_rows": rows}
    return {"qid": qid, "suite": "Q", "outcome": "match", "literal_key": lk, "os": dict(ok), "ch": dict(ok)}


def _validation(max_empty):
    # QA1 answers nothing in 3 of 4 literal sets (75%), QA2 in 1 of 4 (25%, at the limit, passes)
    ents = [_entry("Q18", 0, "a"), _entry("Q18", 0, "b"), _entry("Q18", 0, "c"), _entry("Q18", 5, "d"),
            _entry("Q3", 0, "a"), _entry("Q3", 3, "b"), _entry("Q3", 3, "c"), _entry("Q3", 3, "d")]
    return {"entries": ents, "summary": answers.summarize(ents, max_empty)}


def _unit(run, name, validation):
    ad = os.path.join(run, name, "a1")
    os.makedirs(ad, exist_ok=True)
    json.dump({"current": 1, "attempts": [{"attempt": 1, "status": "done"}]},
              open(os.path.join(run, name, "manifest.json"), "w"))
    json.dump(validation, open(os.path.join(ad, "validation.json"), "w"))
    return ad


def test_g20_failure_leaves_the_scored_set(tmp_path):
    run = str(tmp_path)
    _unit(run, "r1-TC-VAL-01-both", _validation(None))
    assert readings.scored_ids(run, 1) == ["Q18", "Q3"]
    _unit(run, "r1-TC-VAL-02-both", _validation(0.25))
    assert readings.scored_ids(run, 1) == ["Q3"]

    class M:   # the two RunModel reads Report._scored uses
        def validation(self, r):
            return _validation(None)

        def g20_failed(self, r):
            return {"Q18"} if r == 2 else set()

    rep = build.Report.__new__(build.Report)
    rep.m = M()
    sc, note = rep._scored([1, 2])
    assert sc == {"Q3"} and "G-20" in note and "Q18" in note
    sc, note = rep._scored([1])
    assert sc == {"Q18", "Q3"} and "G-20" not in note


class FakeCh:
    def __init__(self, rows_by_filter, error_rows=None):
        self.rows, self.sql = rows_by_filter, []

    def query(self, sql, timeout_s=600, **k):
        self.sql.append(sql)
        if "GROUP BY ServiceName" in sql:
            return {"rows": [["frontend", 10, 1]]}
        n = self.rows.get("access" if "startsWith(Body, 'logtype=ws:access')" in sql else "all", 0)
        return {"rows": [[0, n]]}


@pytest.fixture
def run(monkeypatch, tmp_path):
    import json

    import obench.backends.chhttp as chh
    pools = tmp_path / "pools.json"
    pools.write_text(json.dumps({"error_share": {"frontend": {"rows": 10, "error_rows": 1}}}))

    def go(rows):
        f = FakeCh(rows)
        monkeypatch.setattr(chh, "ChHttp", lambda env: f)
        return invariants.run({"targets": {"os_logs": "a", "os_spans": "b", "os_qlogs": "c",
                                           "clickhouse_database": "db"}}, str(tmp_path / "o"), str(pools)), f
    return go


def test_zero_matching_rows_fail(run):
    r, _ = run({"access": 0, "all": 100000})
    assert not r["pass"] and not r["invariants"]["I-1"]["pass"]
    assert "matched 0 rows" in r["invariants"]["I-1"]["error"] and "I-1" in r["detail"]
    r, _ = run({"access": 0, "all": 0})
    assert all(not r["invariants"][k]["pass"] for k in ("I-1", "I-2", "I-3", "I-4", "I-5"))


def test_row_check_without_expected_totals_or_readings_fails():
    ok, diff = rowcheck.compare({"totals": {}, "groups": {}}, {"totals": {"rows": 5}, "groups": {}})
    assert not ok and diff["totals"]["error"] == "no expected totals"
    assert rowcheck.gate([])["pass"] is False
    assert rowcheck.gate([{"system": "os", "target": "logs", "equal": True}])["pass"] is True


ROOT = Path(__file__).resolve().parents[2]
NOLOAD = str(ROOT / "plans" / "p1-nr1-single-M.yaml")     # a plan without a load step: it reads the data loaded before


# ------------------------------------------------------------------ the data check
def _envs(knobs=None):
    env = fake.fake_env()
    env["fake"] = dict(knobs or {})
    from obench.context import dataset

    def env_of(s):
        return dict(env, system=s, round=1, _round=1, targets={"os_logs": "obench-logs-r1",
                                                                 "os_spans": "obench-spans-r1",
                                                                 "clickhouse_database": "obench_r1"})
    return env, env_of, dataset(env, "S")


def test_one_row_off_fails_and_names_the_count():
    env, env_of, ds = _envs({"identity_fail": ["logs@cs"]})
    rec = datacheck.check(env_of, ["os", "cs"], ds)
    why = datacheck.problem(rec)
    assert not rec["ok"] and "cs logs: rows differ: rows" in why and "load the tier again" in why
    assert [c["ok"] for c in rec["checks"]] == [True, True, False, True]


def test_a_run_whose_data_differs_halts_before_any_unit(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(conductor.Conductor, "run_unit", lambda self, *a: ran.append(a))
    cat = catalog.load()
    plan, _ = cli.load_plan(NOLOAD, cat)
    env = fake.fake_env()
    env["fake"] = {"ddl_differs": ["spans@cs"]}
    r = conductor.run(plan, cat, env, Selection(round_index=1), str(tmp_path), run_id="bad", report=False)
    assert r["state"] == "preflight_failed" and not ran
    assert "cs spans: the table on fake-cs-1 differs" in r["halted"]["reason"]
    assert json.loads((tmp_path / "bad" / "data-check.json").read_text())["checks"][-1]["ok"] is False


ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "ch-exact", "name": "obench-logs-r1"}, "round": 1,
       "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                               "clickhouse_database": "obench_x"}}}


class FakeOs:
    endpoint = "fake"

    def __init__(self):
        self.calls, self.indices, self.pipelines = [], {}, {}

    def json(self, m, p, b=None, timeout_s=None, **k):
        self.calls.append((m, p))
        if p.startswith("/_ingest/pipeline/"):
            n = p.split("/")[3]
            if m == "PUT":
                self.pipelines[n] = b
                return 200, {"acknowledged": True}
            if m == "DELETE":
                return (200, {}) if self.pipelines.pop(n, None) else (404, {})
            return (200, {n: self.pipelines[n]}) if n in self.pipelines else (404, {})
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            assert oslayout.chexact_pipeline_name(ix) in self.pipelines, "the pipeline must exist before its index"
            self.indices[ix] = b
            return 200, {"acknowledged": True}
        if m == "DELETE":
            self.indices.pop(ix, None)
            return 200, {}
        if m == "GET" and "_settings" in p:
            from obench.ossettings import _flat
            return 200, {ix: {"settings": {("index." + k if not k.startswith("index.") else k): v
                                            for k, v in _flat(self.indices[ix]["settings"]).items()}}}
        if m == "GET" and "_mapping" in p:
            return 200, {ix: {"mappings": self.indices[ix]["mappings"]}}
        return 404, {}


def test_ensure_drop_reuse_and_mapping_checks(monkeypatch):
    o = FakeOs()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    rec = os_bulk.OsLoader().ensure_index(ENV, "logs")
    assert rec["created"] and o.calls.index(("PUT", "/_ingest/pipeline/obench-logs-r1-attrs")) < \
        o.calls.index(("PUT", "/obench-logs-r1"))
    assert not [c for c in o.calls if "_index_template" in c[1] or "-write" in c[1]]     # no daily objects
    chk = os_bulk.settings_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    g22 = os_bulk.mapping_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert g22["status"] == "pass", g22["detail"]
    o.pipelines["obench-logs-r1-attrs"] = {"processors": []}
    chk = os_bulk.settings_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert not chk["ok"] and chk["indices"]["obench-logs-r1"]["diff"][-1]["live"] == "differs"
    out = os_bulk.OsLoader().drop(ENV, "logs")
    assert out["pipeline"] == 200 and not o.pipelines and not o.indices


def test_logs_layout_section_of_a_ch_exact_run(tmp_path):
    from obench.report import logslayout
    (tmp_path / "env.json").write_text(json.dumps({"os_logs_layout": ENV["os_logs_layout"],
                                                   "os_spans_layout": {"layout": "improved"}}))
    u = tmp_path / "r1-TC-ING-01-os" / "a1"
    u.mkdir(parents=True)
    (u / "os-indices.json").write_text(json.dumps({"indices": {"obench-logs-r1": {
        "docs": 1000, "store_bytes": 123456789, "primaries": 6,
        "settings": {"sort": {"field": ["@timestamp", "service_name"], "order": ["asc", "asc"]}}}}}))
    r = logslayout.run_record(str(tmp_path))
    assert r["layout"] == "ch-exact" and r["objects"] == {"index": "obench-logs-r1",
                                                          "pipeline": "obench-logs-r1-attrs"}
    assert r["label"] == "logs: ch-exact single, spans: improved"
    for concise in (False, True):
        h = logslayout.html({"run": r}, concise=concise)
        assert "one ch-exact index" in h and "obench-logs-r1-attrs" in h and "@timestamp asc, service_name asc" in h
        assert "severity.text is indexed on OpenSearch only" in h and "day indices" not in h


def v(eq, oc, orows, cc, crows, **kw):
    return compare(eq, oc, orows, cc, crows, **kw)[0]


def test_exact_rules_compare_normalized_values_in_any_column_order():
    assert norm("2026-01-07 23:00:00.120000000") == "2026-01-07 23:00:00.12"
    assert norm("2026-01-07T23:00:00Z") == "2026-01-07 23:00:00"
    assert norm("2026-01-07 23:00:00.123456789", ms=True) == "2026-01-07 23:00:00.123"
    assert norm(3.0) == 3 and norm(True) == 1
    assert v({"rule": "exact"}, ["n"], [[5]], ["n"], [[5]]) == "match"
    assert v({"rule": "exact"}, ["n"], [[5]], ["n"], [[6]]) == "mismatch"
    assert v({"rule": "exact_set"}, ["errors", "svc"], [[2, "a"], [1, "b"]], ["svc", "errors"],
             [["b", 1], ["a", 2]]) == "match"
    assert v({"rule": "exact_set"}, ["x"], [[1]], ["y"], [[1]]) == "mismatch"
    eq = {"rule": "exact_ordered", "key": "s"}
    assert v(eq, ["s", "n"], [["a", 2], ["b", 1]], ["s", "n"], [["a", 2], ["b", 1]]) == "match"
    assert v(eq, ["s", "n"], [["b", 1], ["a", 2]], ["s", "n"], [["a", 2], ["b", 1]]) == "mismatch"
    assert v({"rule": "exact_set"}, ["m"], [[1.0000000001]], ["m"], [[1.0]]) == "match"
    assert v({"rule": "float_abs", "tolerance": 0.01}, ["r"], [[0.125]], ["r"], [[0.13]]) == "match"
    assert v({"rule": "float_abs", "tolerance": 0.01}, ["r"], [[0.10]], ["r"], [[0.13]]) == "mismatch"
    assert degenerate([]) and degenerate([[0, ""]]) and not degenerate([[0, 3]])
    assert strip_limit("SELECT a FROM t WHERE x LIMIT 1 BY Body LIMIT 50") == "SELECT a FROM t WHERE x"
    assert strip_limit("SELECT a FROM t LIMIT 1 BY K8sPodName, Body\nLIMIT 100") == "SELECT a FROM t"


def test_approximate_values_are_judged_against_the_exact_reference():
    eq = {"rule": "exact_set_keys", "keys": ["svc"], "count": "n", "metrics": {"n": "exact", "p99": "percentile"}}
    cols = ["svc", "n", "p99"]
    ref = [["a", 5000, 100.0], ["b", 10, 50.0]]
    os_ = [["a", 5000, 105.0], ["b", 10, 80.0]]     # b: n < 1000, value not compared
    ch = [["a", 5000, 96.0], ["b", 10, 49.0]]
    assert v(eq, cols, os_, cols, ch, ref_cols=cols, ref_rows=ref) == "approx"
    bad = [["a", 5000, 130.0], ["b", 10, 80.0]]
    assert v(eq, cols, bad, cols, ch, ref_cols=cols, ref_rows=ref) == "mismatch"
    assert v(eq, cols, [["a", 4999, 100.0], ["b", 10, 50.0]], cols, ch, ref_cols=cols, ref_rows=ref) == "mismatch"
    assert v({"rule": "distinct"}, ["dc"], [[1010]], ["dc"], [[995]], ref_cols=["dc"], ref_rows=[[1000]]) == "approx"
    assert v({"rule": "distinct"}, ["dc"], [[1100]], ["dc"], [[995]], ref_cols=["dc"], ref_rows=[[1000]]) == \
        "mismatch"
    eq = {"rule": "distinct", "key": "s"}
    assert v(eq, ["s", "d"], [["a", 101]], ["s", "d"], [["a", 100]], ref_cols=["s", "d"], ref_rows=[["a", 100]]) == \
        "approx"
    eq = {"rule": "topn_by_approx_metric", "metric": "p99", "count": "n", "tolerance": "percentile"}
    cols = ["k", "n", "p99"]
    ref = [["a", 2000, 100.0], ["b", 2000, 50.0], ["c", 2000, 49.0]]
    assert v(eq, cols, [["a", 2000, 101.0], ["c", 2000, 49.5]], cols, [["a", 2000, 99.0], ["b", 2000, 50.5]],
             ref_cols=cols, ref_rows=ref[:2]) == "approx"
    eq = {"rule": "exact_set_keys", "metrics": {"dc": "distinct"}}
    cols = ["dc(`pod`)", "svc"]
    assert v(eq, cols, [[101, "a"]], cols, [[100, "a"]], ref_cols=cols, ref_rows=[[100, "a"]]) == "approx"


def test_rules_that_allow_other_rows_check_what_both_systems_must_share():
    eq = {"rule": "topn_ties", "key": "c"}
    a = [[9, "x"], [5, "y"], [3, "p"]]
    b = [[9, "x"], [5, "y"], [3, "q"]]          # tied group at the cut-off may differ
    assert v(eq, ["c", "k"], a, ["c", "k"], b) == "match"
    assert v(eq, ["c", "k"], [[9, "x"], [5, "z"], [3, "p"]], ["c", "k"], b) == "mismatch"
    eq = {"rule": "sorted_prefix", "key": "t", "n": 3}
    a = [["t3", 1], ["t2", 2], ["t1", 3]]
    assert v(eq, ["t", "r"], a, ["t", "r"], [["t3", 1], ["t2", 2], ["t1", 9]]) == "match"
    assert v(eq, ["t", "r"], a, ["t", "r"], [["t3", 1], ["t1", 2], ["t1", 3]]) == "mismatch"
    assert v({"rule": "sorted_prefix", "key": "t"}, ["resource"], [], ["resource.x"], []) == "match"
    eq = {"rule": "any_n", "n": 2}
    cols = ["row_id", "body"]
    calls = []

    def ch_exec(sql):
        calls.append(sql)
        return Result("ok", 0, 1, cols, [[1, "a"], [7, "g"]], 2, 10, 200, None, None)
    assert v(eq, cols, [[7, "g"], [1, "a"]], cols, [[2, "b"], [3, "c"]], ch_exec=ch_exec,
             ch_sql="SELECT RowId AS row_id, Body AS body FROM t WHERE x LIMIT 2") == "match"
    assert "LIMIT" not in calls[0] and "row_id IN (1, 7)" in calls[0]
    assert v(eq, cols, [[7, "zz"], [1, "a"]], cols, [[2, "b"], [3, "c"]], ch_exec=ch_exec,
             ch_sql="SELECT 1 LIMIT 2") == "mismatch"
    assert v(eq, cols, [[1, "a"]], cols, [[2, "b"], [3, "c"]]) == "mismatch"


def test_the_fragment_pool_is_ascii_letters_and_digits(monkeypatch):
    """D-293's precondition: Body ILIKE and OpenSearch ilike select the same rows for fragments of ASCII letters and
    digits. Every like_fragments value the derivation can emit comes from tokens the ClickHouse query keeps with
    match(t, '^[a-z]{5,20}$'); stubbed with a server that applies that filter to tokens with non-ASCII letters,
    capitals, digits and the Kelvin sign, the pool holds only [a-z0-9]+ values (the derivation itself unchanged)."""
    seen = []
    hostile = ["café", "naïve", "\u212aelvin", "ÉCOLE", "Checkout", "abc123def", "timeout", "checkout", "currency",
               "shipping", "recommend", "straße", "payment"]

    class Stub:
        def __init__(self, env):
            pass

        def query(self, sql, database=None, timeout_s=None):
            seen.append(sql)
            if "count() FROM otel_logs" in sql and "SELECT count()" in sql:
                return {"rows": [[1000000]]}
            if "SELECT count() FROM otel_traces" in sql:
                return {"rows": [[1000000]]}
            if "splitByNonAlpha" in sql:
                rx = re.search(r"match\(t, '([^']+)'\)", sql).group(1)
                return {"rows": [[t, 5000] for t in sorted(hostile) if re.search(rx, t)]}
            if "countIf(" in sql:
                n = sql.count("countIf(")
                return {"rows": [[1] * n]}
            return {"rows": []}
    monkeypatch.setattr(P, "ChHttp", Stub)
    monkeypatch.setattr(P, "names", lambda env: {"cs_database": "db"})
    out = P.derive_pools({})
    assert out["like_fragments"] and all(re.fullmatch(r"[a-z0-9]+", f) for f in out["like_fragments"])
    assert set(out["like_fragments"]) == {"checkout", "currency", "payment", "recommend", "shipping", "timeout"}
    assert any("match(t, '^[a-z]{5,20}$')" in s for s in seen)
    # the fake environment's pool too, and the params.yaml spec is unchanged
    from obench.backends import fake
    cat = catalog.load()
    assert all(re.fullmatch(r"[a-z0-9]+", f["value"] if isinstance(f, dict) else f)
               for f in fake.make_pools(cat.params)["like_fragments"])
    assert cat.params["pools"]["frag"]["source"] == "pools.json#like_fragments" and cat.params["pools"]["frag"]["size"] == 8
    assert os.path.exists(ROOT / "queries" / "catalog" / "params.yaml")


ENV_D315_TEXTCHECK_LAYOUT = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


def _validation_d315_textcheck_layout(cat, env):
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


def test_a_changed_catalog_text_is_still_flagged_on_both_layouts():
    cat = catalog.load()
    for env, lay in ((dict(fake.fake_env(), **ENV_D315_TEXTCHECK_LAYOUT), "daily"), (fake.fake_env(), "single")):
        v = _validation_d315_textcheck_layout(cat, env)
        for qid in ("Q2", "Q35", "Q7"):
            w = copy.deepcopy(v)
            e = next(x for x in w["entries"] if x["qid"] == qid)
            e["texts"]["os"] = e["texts"]["os"].replace("| stats", "| head 5 | stats").replace("| head 100", "| head 99")
            if e["texts"]["os"] == next(x for x in v["entries"] if x["qid"] == qid)["texts"]["os"]:
                e["texts"]["os"] += " | head 1"
            assert qid in textcheck.changed(cat, w, lay), (lay, qid)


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
                t = render_e10(q[key], q["macros"], vals)
                assert "${" not in t, (q["id"], key)
        eq = render_eq(q["equivalence"], vals)
        assert "${" not in str(eq)


REPO = Path(__file__).resolve().parents[2]


def _live(layout="improved-np"):
    b = osspans.body("obench-spans-i1", layout)
    m = copy.deepcopy(b["mappings"])
    sa = m["properties"]["span_attributes"]
    sa.pop("type")                                                     # implicit in the capture
    sa["properties"]["browser.language"] = {"type": "keyword", "ignore_above": 8191, "index": False}
    return b, {"settings": copy.deepcopy(b["settings"]), "mapping": m}


def test_template_added_fields_and_implicit_objects_are_not_differences():
    b, live = _live()
    td = template_diff("obench-spans-i1", live, str(REPO), "typed", None, None,
                       {"layout": "improved-np", "name": "obench-spans-i1"})
    assert td["mapping_diff"] == {} and td["mapping_templated"] == 1


def _run(tmp_path, name, env):
    d = tmp_path / name
    d.mkdir()
    (d / "env.json").write_text(json.dumps(env))
    return str(d)


def _sections(html):
    """{label: (header text, field-table rows text, index file text)} of each table of the appendix."""
    import html as H
    out = {}
    for m in re.finditer(r"<h3>(.*?)</h3><p class=\"sm\">(.*?)</p>(.*?)</details>", html, re.S):
        out[m.group(1)] = (" ".join(H.unescape(re.sub(r"<[^>]+>", " ", m.group(2))).split()), H.unescape(m.group(3)))
    return out


def test_chexact_and_improved_runs_show_their_own_files(tmp_path):
    p = _run(tmp_path, "r1", {"os_logs_layout": {"layout": "ch-exact", "name": "obench-logs-r1"},
                              "os_spans_layout": {"layout": "improved", "name": "obench-spans-i1"}})
    assert concise.os_schema_files([p]) == {"logs": "chexact/obench-logs-chexact-index.json",
                                            "spans": "improved/obench-spans-improved-index.json"}
    s = _sections(concise.tables_html(REPO_ROOT, [p]))
    head, rest = s["Logs"]
    assert "OS-OPT index obench-logs-chexact" in head
    assert "{logs}-attrs" in rest                                   # the ch-exact file, not the single one
    assert "<td><code>service_name</code></td><td class=\"mut\">keyword (index: false)</td>" in rest
    assert "<td><code>severity.text</code></td><td class=\"mut\">keyword</td>" in rest      # indexed (D-367)
    assert "<td><code>resource_attr_items</code></td>" in rest     # its own field, OS-OPT only
    assert "ts_bucket_5m" not in rest
    shead, srest = s["Spans"]
    assert "OS-OPT index obench-spans-improved" in shead and "span_attr_items" in srest
