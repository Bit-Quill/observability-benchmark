# SPDX-License-Identifier: Apache-2.0
"""Query texts and the W2 signal: earlier query texts kept with the runs that sent them, the two forms of the
newest-order queries, the W2 names, tables, row checks and file reads, the ClickStack tables, the np2 specs, one text
per execution on both systems, and the plan checks of joins and spilled requests."""
import copy
import functools
import inspect
import json
import os
import sys
from pathlib import Path

import pyarrow.parquet as pq
import pytest
import yaml

from obench import answers, catalog, chschema, datacheck, render, rowcheck, rules, w2schema
from obench.answers import g13, join_limit_in_plan
from obench.backends import fake
from obench.backends.base import Result
from obench.campaign.spec import load_spec
from obench.context import query_ranks, render_context, targets_for
from obench.env import names
from obench.loaders import ch_insert, os_bulk, prebuilt
from obench.report import compare as C, concise, evidence, explain, textcheck
from obench.rundir import Requests, read_requests


# ---------------------------------------- earlier query texts
ROOT = Path(__file__).resolve().parents[2]
LIT = {"t0": "2026-01-07 23:45:00", "t1": "2026-01-08 00:00:00"}
NAMES = {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}
Q25_OLD_PPL = "IF(match_phrase(body, '\"level\":\"ERROR\"'), 1, 0)"
Q25_OLD_CH = "countIf(positionCaseInsensitive(Body, '\"level\":\"error\"') > 0)"


def _qs():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    return {q["id"]: q for q in d["queries"]}


def _now(cat, qid, system, lang):
    q = cat.get(qid)
    return render.expand(q.text(system, lang), dict(LIT, **NAMES), q.macros).strip()


def case_the_report_of_an_earlier_run_shows_the_texts_it_sent():
    cat = catalog.load()
    tpl25, ch25 = cat.get("Q25").text("os", "ppl"), cat.get("Q25").text("cs", "chsql")
    wa = {"queries": {"Q25": {"template": {"ppl": tpl25, "clickhouse_sql": ch25, "clickstack_sql": ch25},
                              "rendered": {"ppl": _now(cat, "Q25", "os", "ppl"), "clickstack_sql": ch25, "round": 1}},
                      "Q36": {"template": {"ppl": cat.get("Q36").text("os", "ppl")}}}}
    old = {"Q25": _now(cat, "Q25", "os", "ppl").replace(textcheck.Q25_PPL, Q25_OLD_PPL),
           "Q36": _now(cat, "Q36", "os", "ppl").replace(textcheck.Q36_PPL, "spath input=body")}
    got = explain.as_run(wa, old)
    r25 = got["queries"]["Q25"]
    assert Q25_OLD_PPL in r25["template"]["ppl"] and Q25_OLD_PPL in r25["rendered"]["ppl"]
    assert Q25_OLD_CH + " AS errors" in r25["template"]["clickstack_sql"] and "log_level" not in r25["rendered"][
        "clickstack_sql"] and r25["rendered"]["round"] == 1
    assert "| spath input=body | stats" in got["queries"]["Q36"]["template"]["ppl"]
    assert "match_phrase" not in wa["queries"]["Q25"]["template"]["ppl"]                    # not mutated
    assert explain.as_run(wa, {"Q25": _now(cat, "Q25", "os", "ppl")}) is wa               # a run of the new text
    assert Q25_OLD_PPL in explain.as_run_ppl(tpl25, old["Q25"], "Q25")
    assert explain.as_run_ppl(tpl25, old["Q25"]) == tpl25                                  # no qid: D-250 only
    assert Q25_OLD_CH in explain.as_run_ch(ch25, old["Q25"], "Q25")
    assert explain.as_run_ch(ch25, _now(cat, "Q25", "os", "ppl"), "Q25") == ch25


def case_the_http_400_explanation_only_for_the_sets_that_sent_the_earlier_text():
    cat = catalog.load()
    now = _now(cat, "Q25", "os", "ppl")

    def rounds(text, source="stored"):
        return [{"os_name": "OS-OPT", "os_version": "3.9.0", "sets": [
            {"qid": "Q25", "test": "TC-VAL-01", "outcome": "error", "details": {},
             "texts": {"source": source, "os": text}}]}]
    old = evidence.explanations(rounds(now.replace(textcheck.Q25_PPL, Q25_OLD_PPL)), cat)
    assert old["Q25"][0][0] == "error" and old["Q25"][0][1].startswith("Runs before the rewrite (D-292)")
    assert "MATCH_PHRASE is not supported as a scalar function" in old["Q25"][0][1]
    assert "Q25" not in evidence.explanations(rounds(now), cat)              # an error of the new text: no stale text
    assert "Q25" in evidence.explanations(rounds(now, source="rendered"), cat)   # a run before stored texts
    q36 = _now(cat, "Q36", "os", "ppl")
    r = [{"sets": [{"qid": "Q36", "test": "TC-VAL-01", "outcome": "error", "details": {},
                    "texts": {"source": "stored", "os": q36}}]}]
    assert evidence.explanations(r, cat) == {}
    r[0]["sets"][0]["texts"]["os"] = q36.replace(textcheck.Q36_PPL, "spath input=body")
    assert evidence.explanations(r, cat)["Q36"][0][1].startswith("Runs before the rewrite (D-292) sent `spath")


def case_both_views_carry_the_text_change_note():
    qs = _qs()
    wa = {"queries": {q: {"title": qs[q]["title"], "level": qs[q]["level"], "data": "logs", "facts": [],
                          "report_note": qs[q]["report_note"]} for q in ("Q25", "Q36")}}
    rows = concise.query_rows({"merged": {"queries": {}}}, wa, catalog.load())
    by = {r["id"]: r for r in rows}
    assert by["Q25"]["text_note"] == qs["Q25"]["report_note"] and by["Q36"]["text_note"].startswith(
        "The PPL text differs from the source query QB11")
    html = concise.query_entry(dict(by["Q25"], rd={}), set())
    assert "<b>Text change:</b> The PPL text differs from the source query QA11" in html


def case_an_earlier_run_lists_the_two_queries_only_in_the_tests_that_ran_them(tmp_path):
    import json
    import subprocess
    import sys
    out = tmp_path / "wa.json"
    subprocess.run([sys.executable, str(ROOT / "tools" / "workloads_appendix.py"), "--json", str(out)], cwd=ROOT,
                   check=True, capture_output=True, timeout=600)
    wa = json.loads(out.read_text())
    cat = catalog.load()
    old = {"Q25": _now(cat, "Q25", "os", "ppl").replace(textcheck.Q25_PPL, Q25_OLD_PPL),
           "Q36": _now(cat, "Q36", "os", "ppl").replace(textcheck.Q36_PPL, "spath input=body")}
    got = explain.as_run(wa, old)
    for t in ("TC-SER-01", "TC-CON-04", "TC-ALR-01"):
        rec = got["tests"][t]
        assert not {"Q25", "Q36"} & set(rec["queries"]), t
        q = [line for line in rec["markdown"].splitlines() if line.startswith("| Queries")][0]
        assert ": " in q and "Q25," not in q.split(": ", 1)[1] and "Q36," not in q.split(": ", 1)[1], (t, q)
    assert {"Q25", "Q36"} <= set(got["tests"]["TC-VAL-01"]["queries"])           # the answer check ran them
    assert got["tests"]["TC-CAP-01"] == wa["tests"]["TC-CAP-01"]
    f = dict(got["queries"]["Q25"]["facts"])
    assert f["T0 tests"] == "TC-VAL-01, TC-VAL-02, TC-CAP-01" and "not sent" in f["Mixes"]
    now = explain.as_run(wa, {"Q25": _now(cat, "Q25", "os", "ppl")})
    assert now is wa and "Q25" in now["tests"]["TC-SER-01"]["queries"]               # a run of the new text


def case_the_escaped_underscore_reaches_the_server_as_one_backslash():
    """The YAML block scalar keeps one backslash, the literal substitution keeps it, and the JSON request body the PPL
    backend sends decodes to the same text: the server receives log\\_level, one backslash."""
    from obench.backends.ppl import OsHttp, PplBackend
    cat = catalog.load()
    tpl = cat.get("Q25").text("os", "ppl")
    assert tpl.count("\\") == 1 and "log\\_level" in tpl and "log\\\\_level" not in tpl
    text = render.render(cat.get("Q25"), "os", "ppl", dict(LIT, **NAMES))
    assert text.count("\\") == 1 and "'%\"log\\_level\":\"error\"%'" in text

    class Http(OsHttp):
        def __init__(self):
            super().__init__("https://os.test", "us-west-2", session=object(), signer=lambda *a: {})
            self.sent = None

        def send(self, method, path, body=None, **kw):
            self.sent = self._encode(method, path, body, headers=kw.get("headers"))
            return 200, b'{"schema": [], "datarows": []}', 0.0, 0.0, None
    h = Http()
    PplBackend({}, http=h).execute(text, timeout_s=5, query_id="q")
    url, data, _ = h.sent
    assert url == "https://os.test/_plugins/_ppl"
    assert b"log\\\\_level" in data       # the JSON body escapes the one backslash (two characters on the wire)
    assert json.loads(data)["query"] == text and json.loads(data)["query"].count("\\") == 1


# ---------------------------------------- newest-order query forms
DESC = ("Q2", "Q6", "Q27", "Q28")
ALL = DESC + ("Q4",)
TUPLE = "ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp)"


def _old(text: str, qid: str) -> str:
    """The text as runs before D-346 sent it."""
    if qid == "Q4":
        return text.replace(TUPLE + " LIMIT", "ORDER BY Timestamp LIMIT")
    return text.replace(TUPLE + " DESC LIMIT", "ORDER BY Timestamp DESC LIMIT")


def case_rounds_of_the_two_forms_are_not_pooled_and_the_views_say_which_text_ran():
    why = textcheck.mixed([{"Q6": {"ch:D-346"}}, {"Q6": {"ch:current"}}])["Q6"]
    assert "ORDER BY Timestamp before D-346" in why and "the sort key's order" in why and why.endswith("not pooled")
    assert textcheck.mixed([{"Q30": {"ch:D-293"}}, {"Q30": {"ch:current"}}])["Q30"].count("Body ILIKE") == 1
    assert explain.ch_sent("Q28", ("D-346",)) == ("These runs sent the earlier ClickHouse text, ORDER BY Timestamp DESC "
                                                  "(before D-346).")
    assert explain.ch_sent("Q4", ("current",)) == "These runs sent ORDER BY (toStartOfFiveMinutes(Timestamp), "\
                                                  "Timestamp) (D-346)."
    assert "not pooled" in explain.ch_sent("Q2", ("D-346", "current"))
    assert explain.ch_sent("Q30", ("D-293",)).endswith("(before D-293).") and explain.ch_sent("Q5", ("D-346",)) is None


def case_the_comparison_reads_the_forms_by_revision():
    pre = C.ch_text_forms({"ch_text_forms": {"Q30": ["current"], "Q32": ["current"]}})       # built before D-346
    assert pre["Q30"] == ["current"] and all(pre[q] == ["D-346"] for q in ALL)
    now = {"ch_text_forms": {"Q30": ["current"], "Q32": ["current"], "Q6": ["current"]},
           "ch_text_decisions": ["D-293", "D-346"]}
    assert C.ch_text_forms(now) == {"Q30": ["current"], "Q32": ["current"], "Q6": ["current"]}
    d = C.ch_text_differs([now, {"ch_text_forms": {"Q30": ["current"], "Q32": ["current"]}}], ["A", "B"])
    assert set(d) == {"Q6"} and d["Q6"] == ("ClickHouse text differs (D-346): A sent the D-346 text (the sort key's "
                                            "order); B sent the text before D-346 (ORDER BY Timestamp)")
    assert set(C.CH_TEXT_QUERIES) == set(ALL) | {"Q30", "Q32"}


def case_on_the_daily_layout_both_clickhouse_forms_pass_the_text_check_beside_the_d303_ppl_texts():
    """D-315 reconciled: a daily run's PPL texts are compared in the layout's form (D-303 sort), its ClickHouse texts
    as on the single layout; the current (D-346) and the earlier ClickHouse form are both accepted on either layout,
    and the earlier one is the run's own form (not pooled)."""
    from obench.backends import fake
    cat = catalog.load()
    for env, lay in ((dict(fake.fake_env(), **DAILY), "daily"), (fake.fake_env(), "single")):
        v = _validation(cat, env)
        assert textcheck.changed(cat, v, lay) == {}, lay
        cur = {e["qid"]: e for e in v["entries"] if e["qid"] in ALL}
        assert set(cur) == set(ALL)
        for q, e in cur.items():
            assert TUPLE in e["texts"]["ch"] and textcheck.entry_forms(e) >= {"ch:current"}, (lay, q)
            if lay == "daily":
                assert "ts_bucket_5m" in e["texts"]["os"], q          # D-303's sort, beside D-346's order
        old = copy.deepcopy(v)
        for e in old["entries"]:
            if e["qid"] in ALL:
                e["texts"]["ch"] = _old(e["texts"]["ch"], e["qid"])
                assert textcheck.ch_form(e["qid"], e["texts"]["ch"]) == "D-346", (lay, e["qid"])
        assert textcheck.changed(cat, old, lay) == {}, lay
        bad = copy.deepcopy(v)
        e = next(x for x in bad["entries"] if x["qid"] == "Q6")
        e["texts"]["ch"] = e["texts"]["ch"].replace(TUPLE + " DESC LIMIT", "ORDER BY ServiceName DESC LIMIT")
        assert "Q6" in textcheck.changed(cat, bad, lay), lay


DAILY = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "daily", "name": "obench-logs-d1"}}


def _validation(cat, env):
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


# ---------------------------------------- the W2 signal
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))
ROOT_w2 = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    from obgen import w2
    d = str(tmp_path_factory.mktemp("w2sig"))
    man, pools, _ = w2.generate(d, "XS", 42, 1, {"rows": 30000, "rows_per_file": 10000})
    return d, man


def case_w1_names_targets_signals_and_catalog_unchanged():
    env = {"round": 1, "round_targets": {"1": {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                                               "clickhouse_database": "obench_r1"}}}
    assert names(env) == {"load": "r1", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1",
                          "ch_database": "obench_r1", "cs_database": "obench_r1_cs"}
    assert set(targets_for(env, 1)) == {"load", "os_logs", "os_spans", "clickhouse_database", "clickstack_database"}
    assert datacheck.signals_of({}) == ("logs", "spans") and set(os_bulk.TARGETS) == {"logs", "spans"}
    assert catalog.load_for().workload == "w1" and catalog.load_for("w2").workload == "w2"
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")
    with pytest.raises(ValueError):
        catalog.load_for("w3")


def case_w2_names_and_targets_from_the_load_or_the_round():
    env = {"workload": "w2", "round": 1, "round_targets": {"1": {"load": "r1", "os_logs": "obench-logs-r1",
                                                                  "os_spans": "obench-spans-r1",
                                                                  "clickhouse_database": "obench_r1"}}}
    n = names(env)
    assert (n["os_w2"], n["w2_database"]) == ("obench-w2-r1", "obench_r1_w2")
    env["round_targets"]["1"].update(os_w2="obench-nr2-w2", w2_database="obench_nr2_w2")    # a scratch preview
    assert (names(env)["os_w2"], names(env)["w2_database"]) == ("obench-nr2-w2", "obench_nr2_w2")
    t = targets_for(env, 1)
    assert (t["os_w2"], t["w2_database"]) == ("obench-nr2-w2", "obench_nr2_w2")
    assert datacheck.signals_of(env) == ("w2",)
    assert chschema.database_for(names(env), "cs", "w2") == "obench_nr2_w2"
    assert chschema.database_for(names(env), "cs", "logs") == "obench_r1_cs"


def case_clickhouse_table_ddl_and_insert():
    assert chschema.table("cs", "w2") == chschema.table("ch", "w2") == "w2_logs"
    assert chschema.local_ddl("cs", "obench_r1_w2", "w2") == w2schema.local_ddl("obench_r1_w2")
    assert chschema.dist_ddl("cs", "obench_r1_w2", "w2", "obench") == w2schema.dist_ddl("obench_r1_w2", "obench")
    sql = ch_insert.insert_sql("obench_r1_w2", "w2", [], "cs")
    from obgen import w2
    cols = sql.split("(", 1)[1].split(")", 1)[0].split(", ")
    assert sql.startswith("INSERT INTO obench_r1_w2.w2_logs (") and cols == w2.COLUMNS
    assert "toIPv4(pod_ip)" in sql and "toIPv4(client_ip)" in sql and sql.endswith("FORMAT Parquet")
    assert "row_id" not in sql


def case_row_check_expected_values_and_readings(ds):
    d, man = ds
    from obench.context import files_for
    exp = rowcheck.expected({"root": d, "manifest": man}, ("w2",))["w2"]
    t = __import__("pyarrow").concat_tables([pq.read_table(os.path.join(d, f["path"])) for f in man["files"]]).drop(
        ["timestamp"]).to_pydict()
    assert exp["totals"]["rows"] == 30000 == sum(exp["groups"].values())
    assert exp["totals"]["status_5xx"] == sum(1 for s in t["http_status"] if s >= 500)
    assert exp["totals"]["bytes_mod_p"] == sum(b % rowcheck.P for b in t["bytes"])
    assert exp["totals"]["trace_ids"] == len({x for x in t["trace_id"] if x})
    from obgen import w2
    assert all(k.split("|")[0] in w2.CONTAINERS for k in exp["groups"])
    q = rowcheck.ch_sql("db", "cs", "w2")
    assert "FROM db.w2_logs" in q["totals"] and q["totals_names"] == list(rowcheck.W2_TOTALS)
    p = rowcheck.os_ppl("obench-w2-r1", "w2")
    assert p["group_cols"] == ("container", "day", "level") and "source=obench-w2-r1" in p["totals"]
    assert files_for({"root": d, "manifest": man}, "w2")


def case_w2_row_fetch_key_and_predicate_text():
    cols = ["timestamp", "message", "request_id"]
    assert rules.row_key_columns(cols) == ["timestamp", "request_id"]
    assert rules.row_key_columns(["row_id", "timestamp", "request_id"]) == ["row_id"]
    assert rules.row_key_columns(["@timestamp", "body", "request_id", "timestamp"]) == ["@timestamp", "body"]
    t = answers.fetch_text("SELECT * FROM w2_logs WHERE x = 1 ORDER BY timestamp DESC LIMIT 100", cols,
                           [["2026-01-01 00:00:01", "m", "ab12"], ["2026-01-01 00:00:02", "m", "0f"]])
    assert t == ("SELECT * FROM (SELECT * FROM w2_logs WHERE x = 1 ORDER BY timestamp DESC) WHERE request_id IN "
                 "('0f', 'ab12')")
    with pytest.raises(ValueError):
        answers.fetch_text("SELECT 1 LIMIT 1", cols, [["t", "m", "x' OR '1'='1"]])
    # D-350: a background line has no request id and is fetched by its time among the rows without one
    t = answers.fetch_text("SELECT * FROM w2_logs WHERE x = 1 LIMIT 100", cols,
                           [["2026-01-01 00:00:01.250", "m", ""], ["2026-01-01 00:00:02", "m", "0f"]])
    assert t == ("SELECT * FROM (SELECT * FROM w2_logs WHERE x = 1) WHERE request_id IN ('0f') OR (request_id = '' "
                 "AND toUnixTimestamp64Milli(timestamp) IN (1767225601249, 1767225601250, 1767225601251))")
    assert answers.fetch_text("SELECT * FROM w2_logs LIMIT 1", cols, [["2026-01-01 00:00:01", "m", ""]]).endswith(
        "WHERE (request_id = '' AND toUnixTimestamp64Milli(timestamp) IN (1767225600999, 1767225601000, 1767225601001))")


def case_prepare_refuses_a_w2_dataset_without_its_pools(tmp_path):
    """D-359: the manifest does not list pools.json; without it every W2 query would render placeholder literals."""
    from obench import prepare
    man = json.load(open(os.path.join(ROOT_w2, "samples", "w2", "XS.manifest.json")))

    def fetch(env, prefix, dest, workers=8):
        os.makedirs(dest, exist_ok=True)
        return {"manifest": man, "files": 4}
    with pytest.raises(RuntimeError, match="has no pools.json"):
        prepare.add_w2({}, str(tmp_path), {"S": "p"}, fetch, lambda env, prefix, d: None)

    def other(env, prefix, d):
        p = os.path.join(str(d), "pools.json")
        open(p, "w").write(json.dumps({"workload": "w1"}))
        return p
    with pytest.raises(RuntimeError, match="not w2"):
        prepare.add_w2({}, str(tmp_path), {"S": "p"}, fetch, other)


def case_w2_files_are_read_in_small_batches_and_every_row_is_sent(ds, monkeypatch, tmp_path):
    """D-352: a W2 file is read 2,000 rows at a time (W1 files 20,000), and every row still reaches a bulk."""
    d, man = ds
    sizes, sent = [], []
    real = pq.ParquetFile.iter_batches

    def spy(self, *a, **kw):
        sizes.append(kw.get("batch_size"))
        return real(self, *a, **kw)

    class Os:
        def json(self, method, path, body=None, **k):
            sent.append(body.count(b"\n") // 2)
            return 200, {"errors": False}
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", spy)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: Os())
    f = os.path.join(d, man["files"][0]["path"])
    st = os_bulk._bulk_file((f, "w2", "obench-w2-r1", "https://x", "us-west-2",
                             {"progress": str(tmp_path), "layout": "single"}))
    assert sizes == [os_bulk.W2_BATCH_ROWS] == [2000]
    assert st["docs"] == sum(sent) == man["files"][0]["rows"] and not st["item_errors"]


# ---------------------------------------- ClickStack tables


def case_g17_reads_the_clickstack_tables(monkeypatch, tmp_path):
    from obench.qualify import invariants
    seen = []

    class H:
        def __init__(self, env):
            pass

        def query(self, sql, **k):
            seen.append(sql)
            return {"rows": [[0, 1]]}
    import obench.backends.chhttp as chh
    monkeypatch.setattr(chh, "ChHttp", H)
    invariants.run({"targets": {"os_logs": "a", "os_spans": "b", "clickhouse_database": "db"}}, str(tmp_path))
    assert seen and all("db_cs." in s for s in seen if " FROM db" in s)
    assert any("db_cs.otel_traces" in s for s in seen) and not any("otel_spans" in s for s in seen)


# ---------------------------------------- np2 specs


def case_the_np2_specs_run_the_unindexed_layouts_with_both_caches_off(name):
    s = load_spec(str(ROOT / "campaigns" / name))
    assert s.doc["name"] == name[:-len(".yaml")]
    for j in s.jobs:
        assert j.kind == "round" and j.round == 1 and not j.teardown, j.id
        assert j.params["os_index_caches"] == "off"
        assert j.params["ch_query_settings"] == {"use_query_condition_cache": 0, "enable_filesystem_cache": 0}
        assert j.params["os_expect_cluster_settings"] == {"search.concurrent.max_slice_count": "CPU"}
        tier = j.params["tiers"][0]
        if j.params.get("workload") == "w2":
            assert j.plan == "plans/w2-%s.yaml" % tier
        else:
            assert j.plan == "plans/p1-np2-full-%s.yaml" % tier
            assert j.params["os_logs_layout"] == {"layout": "ch-exact-np", "name": "obench-logs-r1"}
            assert j.params["os_spans_layout"] == {"layout": "improved-np", "name": "obench-spans-i1"}
    txt = (ROOT / "campaigns" / name).read_text()
    assert "amazonaws" not in txt and "arn:" not in txt


# ---------------------------------------- one text per execution


def case_same_text_on_both_systems_for_the_same_execution():
    cat = catalog.load()
    rc = render.RenderContext(cat.params, render.Pools(cat.params["pools"], fake.make_pools(cat.params)),
                              {"os_logs": "l", "os_spans": "s", "os_qlogs": "q", "os_qlogs_tpl": "qt",
                               "clickhouse_database": "d"}, ranks=query_ranks(cat))
    q = cat.get("Q10")
    a = render.literals(q, 1, 3, "hot", rc, block="TC-SER-01")
    b = render.literals(q, 1, 3, "hot", rc, block="TC-SER-01")
    assert a == b and a["t0"] in render.render(q, "os", "ppl", a) and a["t0"] in render.render(q, "ch", "chsql", a)
    c = render.literals(q, 1, 3, "hot", rc)           # no block: the unshifted grid window
    assert c["t1"] != a["t1"]


# ---------------------------------------- plan checks and edge cases
def _res(i):
    return Result(status="ok", t_start_ns=i, t_end_ns=i + 1_000_000, columns=[], rows=None, n_rows=1, n_bytes=1,
                  http_status=200, error=None, server_query_id=None)


def case_requests_spill(tmp_path):
    rq = Requests("cli-a", spill_dir=str(tmp_path / "parts"), spill_rows=3)
    for i in range(10):
        rq.add(_res(i), qid="Q%d" % i, query_id="x", purpose="hot", i=i, t_sched_ns=i)
    assert rq.n_rows == 10 and len(rq.rows) == 10
    assert [r["qid"] for r in rq.rows[4:7]] == ["Q4", "Q5", "Q6"]
    assert [r["iter"] for r in rq.iter_from(8)] == [8, 9]
    assert rq.rows[-1]["qid"] == "Q9"
    out = rq.write(str(tmp_path / "requests.parquet"))
    assert [r["iter"] for r in read_requests(out)] == list(range(10))
    assert not (tmp_path / "parts").exists()


class _Q:
    id = "A5"


def case_g13_join_right_side():
    ok = g13(_Q(), {}, _res(0), _res(0), 10000, {"maxout": 50000, "rows": 49999})
    assert ok["status"] == "pass"
    bad = g13(_Q(), {}, _res(0), _res(0), 10000, {"maxout": 50000, "rows": 50000})
    assert bad["status"] == "fail" and "subsearch_maxout" in bad["reason"]


class _Explain:
    def __init__(self, plan=None):
        self.plan = plan

    def explain(self, text):
        if self.plan is None:
            return Result(status="error", t_start_ns=0, t_end_ns=1, http_status=400, error="bad request")
        return Result(status="ok", t_start_ns=0, t_end_ns=1, columns=["plan"], rows=[[self.plan]], n_rows=1,
                      http_status=200)


def case_join_limit_in_plan():
    # plans as OS-OPT's _plugins/_ppl/_explain returns them: the Calcite route adds a JOIN_SUBSEARCH_MAXOUT limit
    # on the right side; the analytics engine route of an OPTIMIZED domain adds only QUERY_SIZE_LIMIT at the top
    calcite = ('{"calcite": {"logical": "LogicalSystemLimit(fetch=[10000], type=[QUERY_SIZE_LIMIT])\\n  LogicalJoin('
               'condition=[...], joinType=[inner])\\n    LogicalSystemLimit(fetch=[50000], type=[JOIN_SUBSEARCH_MAXOUT])"}}')
    analytics = ('{"calcite": {"logical": "LogicalSystemLimit(fetch=[10000], type=[QUERY_SIZE_LIMIT])\\n  LogicalJoin('
                 'condition=[...], joinType=[inner])\\n    LogicalFilter(condition=[...])"}}')
    assert join_limit_in_plan(_Explain(calcite), "source=x | join ...") is True
    assert join_limit_in_plan(_Explain(analytics), "source=x | join ...") is False
    assert join_limit_in_plan(_Explain(None), "source=x | join ...") is None


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_a_run_keeps_the_query_texts_it_sent(tmp_path):
    _cases(tmp_path,
           case_the_report_of_an_earlier_run_shows_the_texts_it_sent,
           case_the_http_400_explanation_only_for_the_sets_that_sent_the_earlier_text,
           case_both_views_carry_the_text_change_note,
           case_an_earlier_run_lists_the_two_queries_only_in_the_tests_that_ran_them,
           case_the_escaped_underscore_reaches_the_server_as_one_backslash)


def test_the_two_forms_of_the_newest_order_queries(tmp_path):
    _cases(tmp_path,
           case_on_the_daily_layout_both_clickhouse_forms_pass_the_text_check_beside_the_d303_ppl_texts,
           case_rounds_of_the_two_forms_are_not_pooled_and_the_views_say_which_text_ran,
           case_the_comparison_reads_the_forms_by_revision)


def test_the_w2_signal_names_tables_row_checks_and_file_reads(tmp_path, ds):
    _cases(tmp_path,
           case_w1_names_targets_signals_and_catalog_unchanged,
           case_w2_names_and_targets_from_the_load_or_the_round,
           case_clickhouse_table_ddl_and_insert,
           case_row_check_expected_values_and_readings,
           case_w2_row_fetch_key_and_predicate_text,
           case_prepare_refuses_a_w2_dataset_without_its_pools,
           case_w2_files_are_read_in_small_batches_and_every_row_is_sent,
           ds=ds)


def test_clickstack_tables_np2_specs_one_text_per_execution_and_plan_checks(tmp_path):
    _cases(tmp_path,
           case_g17_reads_the_clickstack_tables,
           functools.partial(case_the_np2_specs_run_the_unindexed_layouts_with_both_caches_off, name="p1-os39-np2.yaml"),
           functools.partial(case_the_np2_specs_run_the_unindexed_layouts_with_both_caches_off, name="p1-os39-np2-w2.yaml"),
           case_same_text_on_both_systems_for_the_same_execution,
           case_requests_spill,
           case_g13_join_right_side,
           case_join_limit_in_plan)
