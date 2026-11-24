# SPDX-License-Identifier: Apache-2.0
"""D-292: Q25 and Q36 are rewritten so OpenSearch runs them and both engines select the same rows; neither is
unsupported, so the mixes and alert templates carry them; a report of runs before the rewrite shows the texts those
runs sent, keeps their records as their own text (no D-147 change) and explains their HTTP 400; a run of the current
text shows no stale error explanation; both report views carry the text-change note."""
import json
import re
from pathlib import Path

import yaml

from obench import catalog, render
from obench.report import concise, evidence, explain, textcheck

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


def test_the_new_texts_and_no_unsupported_entry():
    qs, cat = _qs(), catalog.load()
    assert not any(q.get("unsupported") for q in qs.values())
    p25 = qs["Q25"]["ppl"]
    assert ("eval is_error = IF(LIKE(LOWER(body), '%\"level\":\"error\"%') OR LIKE(LOWER(body), "
            "'%\"log\\_level\":\"error\"%'), 1, 0)") in p25 and "match_phrase" not in p25
    both = ("countIf(positionCaseInsensitive(Body, '\"level\":\"error\"') > 0 OR positionCaseInsensitive(Body, "
            "'\"log_level\":\"error\"') > 0) AS errors")
    assert both in qs["Q25"]["clickhouse_sql"] and both in cat.get("Q25").text("cs", "chsql")
    assert "`__hdx_materialized_k8s.namespace.name`" in cat.get("Q25").text("cs", "chsql")
    # the only LIKE wildcards are the % at both ends: every _ inside a pattern is escaped (D-292)
    pats = re.findall(r"LIKE\(LOWER\(body\), '([^']*)'\)", p25)
    assert pats == ['%"level":"error"%', '%"log\\_level":"error"%']
    for pat in pats:
        assert "%" not in pat[1:-1] and pat.count("_") == pat.count("\\_")
    assert "| spath input=body path=LOG_LEVEL output=LOG_LEVEL | stats count() as cnt by LOG_LEVEL" in qs["Q36"]["ppl"]
    assert "nullIf(JSONExtractString(Body, 'LOG_LEVEL'), '')" in qs["Q36"]["clickhouse_sql"]
    for q in ("Q25", "Q36"):
        e = qs[q]
        assert e["translation"] == "provisional" and e["explain_earlier"] == ["error"]
        assert any(n.startswith("Changed (D-292): ") for n in e["source_notes"]), q
        assert "differs from the source query" in e["report_note"] and "Runs before D-292" in e["report_note"], q
    assert "LOG_LEVEL key is ERROR" in qs["Q25"]["report_note"]
    # the answer rule says the _ is escaped, so both engines make the same substring test
    assert "escaped in the PPL pattern (log\\_level)" in qs["Q25"]["equivalence"]["note"]
    assert "log<c>level" not in qs["Q25"]["equivalence"]["note"]
    # OpenSearch returns the rate with 5 decimals: compared within 0.0001, the counts exactly
    eq = qs["Q25"]["equivalence"]
    assert eq["metrics"] == {"total": "exact", "errors": "exact", "error_rate": "float_abs"} and eq["tolerance"] == 0.0001


def test_the_q25_rule_passes_a_rate_with_5_decimals_and_fails_a_wrong_count():
    from obench import rules
    eq = catalog.load().get("Q25").equivalence
    cols = ["total", "errors", "resource.attributes.k8s.namespace.name", "error_rate"]
    ch = {"columns": cols, "rows": [[28450, 118, "shop-catalog", 0.4147627416520211], [1000, 0, "shop-edge", 0.0]]}
    os_ = {"columns": cols, "rows": [[28450, 118, "shop-catalog", 0.41476], [1000, 0, "shop-edge", 0.0]]}
    assert rules.compare(eq, os_, ch)["outcome"] == "match"
    bad = {"columns": cols, "rows": [[28450, 117, "shop-catalog", 0.41124], [1000, 0, "shop-edge", 0.0]]}
    assert rules.compare(eq, bad, ch)["outcome"] == "mismatch"


def test_mixes_alert_templates_and_timed_tests_carry_both():
    cat = catalog.load()
    w = cat.mixes["M-Q"]["weights"]
    assert w["Q25"] == 5.833 and w["Q36"] == 2.143 and len(w) == 20
    assert abs(sum(w.values()) - 95.714) < 1e-9
    assert cat.alerts["templates"] == {"window_only": ["Q17", "Q26", "Q25", "Q15"], "per_service": ["Q7", "Q14"]}
    assert {"Q25", "Q36"} <= set(cat.resolve("all", timed=True))
    assert cat.resolve("mix:M-Q", timed=True) == list(w)


def test_a_round_of_the_earlier_texts_keeps_them_as_its_own():
    cat = catalog.load()
    for qid, ch_sys in (("Q25", "cs"), ("Q25", "ch"), ("Q36", "cs")):
        os_now = _now(cat, qid, "os", "ppl")
        ch_now = _now(cat, qid, ch_sys, "chsql")
        if qid == "Q25":
            os_old = os_now.replace(textcheck.Q25_PPL, Q25_OLD_PPL)
            ch_old = ch_now.replace(textcheck.Q25_CH, Q25_OLD_CH)
            assert ch_old != ch_now
        else:
            os_old, ch_old = os_now.replace(textcheck.Q36_PPL, "spath input=body"), ch_now
        assert os_old != os_now

        def val(o, c):
            return {"entries": [{"qid": qid, "literals": LIT, "ch_system": ch_sys, "texts": {"os": o, "ch": c}}]}
        assert textcheck.changed(cat, val(os_now, ch_now)) == {}, qid
        assert textcheck.changed(cat, val(os_old, ch_old)) == {}, qid          # its own text, as it ran before
        assert qid in textcheck.changed(cat, val(os_now + " | head 1", ch_now))
        assert textcheck.earlier(qid, os_old) == "D-292" and textcheck.earlier(qid, os_now) is None
        assert textcheck.as_earlier(qid, os_now) == os_old and textcheck.as_earlier(qid, ch_now, "ch") == ch_old
    # the query-scoped revisions never apply to another query and are no pooling forms (D-250 keeps its own)
    assert textcheck.earlier("Q35", "x | spath input=body | stats count()") is None
    assert textcheck.form("x | spath input=body | stats count()") is None and not textcheck.touched(Q25_OLD_PPL)
    other = {"entries": [{"qid": "Q36", "literals": LIT, "ch_system": "cs",
                          "texts": {"os": _now(cat, "Q36", "os", "ppl").replace(textcheck.Q36_PPL, "spath x")}}]}
    assert "Q36" in textcheck.changed(cat, other)


def test_the_report_of_an_earlier_run_shows_the_texts_it_sent():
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


def test_the_http_400_explanation_only_for_the_sets_that_sent_the_earlier_text():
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


def test_both_views_carry_the_text_change_note():
    qs = _qs()
    wa = {"queries": {q: {"title": qs[q]["title"], "level": qs[q]["level"], "data": "logs", "facts": [],
                          "report_note": qs[q]["report_note"]} for q in ("Q25", "Q36")}}
    rows = concise.query_rows({"merged": {"queries": {}}}, wa, catalog.load())
    by = {r["id"]: r for r in rows}
    assert by["Q25"]["text_note"] == qs["Q25"]["report_note"] and by["Q36"]["text_note"].startswith(
        "The PPL text differs from the source query QB11")
    html = concise.query_entry(dict(by["Q25"], rd={}), set())
    assert "<b>Text change:</b> The PPL text differs from the source query QA11" in html


def test_the_appendix_record_carries_the_note(tmp_path):
    import json
    import subprocess
    import sys
    out = tmp_path / "wa.json"
    subprocess.run([sys.executable, str(ROOT / "tools" / "workloads_appendix.py"), "--json", str(out)], cwd=ROOT,
                   check=True, capture_output=True, timeout=600)
    q = json.loads(out.read_text())["queries"]
    assert q["Q25"]["report_note"] == _qs()["Q25"]["report_note"] and q["Q36"]["report_note"]
    assert q["Q1"].get("report_note") is None
    facts = dict(q["Q25"]["facts"])
    assert "Known exclusion" not in facts and "Changed (D-292)" in facts["Source"]


def test_an_earlier_run_lists_the_two_queries_only_in_the_tests_that_ran_them(tmp_path):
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


def test_the_escaped_underscore_reaches_the_server_as_one_backslash():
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
