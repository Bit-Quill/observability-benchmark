# SPDX-License-Identifier: Apache-2.0
"""D-256..D-261: the sixth round of report accuracy fixes. The published reading beside the second latency reading is
the headline, and both are over the headline's queries (D-256). The results card's cost row shows an external domain
apart (D-257). The round page's query note says kept and scored (D-258). The tier's title names the campaigns per
test (D-259). A value a record does not hold reads "not recorded" (D-260). CH is defined with its schema on the
concise and round pages (D-261). The Mission Control side of D-259 is tested in mission-control/src/compare-view.test.ts.
Made-up values only."""
import json
import math
import re

from obench import catalog
from obench.report import campaign, compare as C, concise, envinfo, evidence, readings, readings_html as RH
from obench.report.explain import Explainer

from test_d184_serial_failures import _run


def _geo(xs):
    return math.exp(sum(math.log(x) for x in xs) / len(xs))


def _text(h: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", h)).replace("&#x27;", "'")


def _ex(doc):
    return Explainer(catalog.REPO_ROOT, json.loads(json.dumps(doc)), {})


# ------------------------------------------------------------------ D-256
def test_the_readings_are_over_the_headlines_queries(tmp_path, monkeypatch):
    run = tmp_path / "stk-r"
    (run / "r1-TC-SER-01-os").mkdir(parents=True)
    pub = {"Q1": 2.0, "Q2": 3.0, "Q3": 4.0, "Q9": 9.0, "Q38": 8.0}
    monkeypatch.setattr(readings, "published_ratios", lambda r, b=None: dict(pub))
    monkeypatch.setattr(readings, "scored_ids", lambda r, n: ["Q1", "Q2", "Q3", "Q9", "Q38"])
    # the round report left Q9 and Q38 out for failed executions: their ratios come from successful samples only
    monkeypatch.setattr(readings, "_round_report", lambda r, b=None: {"excluded": {"failed": ["Q9", "Q38"]}})
    ser = {("TC-SER-01", "os"): {q: 10.0 * v for q, v in pub.items()}, ("TC-SER-04", "ch"): {q: 4.0 for q in pub}}
    monkeypatch.setattr(readings, "_hot_medians", lambda r, n, t, s: ser.get((t, s), {}))
    monkeypatch.setattr(readings, "ch_repeat_model", lambda r, n: None)
    h = readings.headline([str(run)])
    rec = h["rounds"]["stk-r"]
    assert rec["published"]["n"] == 3 and rec["published"]["overall"] == _geo([2.0, 3.0, 4.0])
    assert rec["second"]["n"] == 3 and set(rec["second"]["per_query"]) == {"Q1", "Q2", "Q3"}
    assert h["merged"]["published"]["n"] == [3] and h["merged"]["second"]["n"] == [3]
    # a round report without failed executions keeps the answer gate's set, as before
    monkeypatch.setattr(readings, "_round_report", lambda r, b=None: {})
    assert readings.headline([str(run)])["rounds"]["stk-r"]["published"]["n"] == 5
    # D-250: a query whose rounds ran two forms of its text, which the campaign report leaves out of every round's
    # scores, is in no reading either
    from obench.report import textcheck
    run2 = tmp_path / "stk-s"
    (run2 / "r1-TC-SER-01-os").mkdir(parents=True)
    forms = {str(run): {"Q2": {"D-250"}}, str(run2): {"Q2": {"current"}}}
    monkeypatch.setattr(textcheck, "run_forms", lambda p: forms.get(p, {}))
    h = readings.headline([str(run), str(run2)])
    assert [h["rounds"][r]["published"]["n"] for r in ("stk-r", "stk-s")] == [4, 4]
    assert "Q2" not in h["rounds"]["stk-r"]["second"]["per_query"]
    assert readings.headline([str(run)])["rounds"]["stk-r"]["published"]["n"] == 5      # one form: as before


def _rdoc(sens=True, source="TC-SER-04", n=(40,)):
    sec = {"overall": 2.39, "per_round": [2.39], "n": list(n), "source": source, "categories": {},
           "label": "OS-OPT TC-SER-01 / CH TC-SER-04 (ClickHouse query condition cache off)"}
    doc = {"readings": {"headline": {"rounds": {"r": {"second": {"executions": {"os": 1, "ch": 1}}}}, "merged": {
        "published": {"overall": 2.27, "per_round": [2.27], "n": list(n), "categories": {}}, "second": sec}}},
        "merged": {"overall": {"geomean": 2.27, "n": n[0], "per_stack": [2.27]}}}
    if sens:
        doc["merged"]["sensitivity"] = {"geomean": 2.39, "n": 42}
    return doc


def test_the_texts_name_the_headline_and_its_queries():
    ex = _ex(_rdoc())
    card = _text(RH.headline_card(ex))
    assert "OS-OPT/CH over the 40 scored queries, the headline's:" in card
    assert "Published (the headline, every timed execution of those queries): 2.27." in card
    assert "The queries left out for failed executions are in neither: the sensitivity reading adds them back." in card
    assert "every timed execution):" not in card
    cav = _text("".join(RH.caveats(ex)))
    assert ("the second reading times ClickHouse again with its query condition cache off (TC-SER-04): 2.39 overall "
            "against 2.27 published, both over the 40 scored queries.") in cav
    assert ") (" not in cav
    exp = _text(RH.headline_explain(ex))
    assert "Published: the headline, every timed execution of TC-SER-01 over the 40 scored queries, 2.27 overall." in exp
    assert "over the same queries, 2.39 overall." in exp
    sec = _text(RH.headline_section(ex))
    assert "published (the headline)" in sec and "Every column is over the 40 scored queries." in sec
    # no failed executions: no sensitivity note; a TC-VAL second reading keeps its first-executions wording;
    # rounds of different counts, and a report built before the counts were recorded
    ex2 = _ex(_rdoc(sens=False, source="TC-VAL", n=(40, 39)))
    assert "in neither" not in _text(RH.headline_card(ex2))
    assert "keeps first executions only" in _text("".join(RH.caveats(ex2)))
    assert "the scored queries, per round 40, 39" in _text(RH.headline_card(ex2))
    d3 = _rdoc()
    del d3["readings"]["headline"]["merged"]["second"]["n"]
    assert "OS-OPT/CH over the scored queries, the headline's:" in _text(RH.headline_card(_ex(d3)))
    assert concise.test_result("TC-SER-04", _rdoc(), []) == ("OS-OPT / CH 2.39× with the CH query condition cache off over "
                                                      "the 40 scored queries of the headline")


# ------------------------------------------------------------------ D-257
def test_the_cost_row_shows_an_external_domain_apart():
    cost = {"1": {"hours": 5.285, "usd_per_h": 11.0237, "usd": 58.2603, "os_external": True, "own_usd_per_h": 5.6447,
                  "own_usd": 29.8322, "external_os_usd_per_h": 5.379, "external_os_usd": 28.428,
                  "queries_per_usd_at_knee": {"os": None, "ch": None}}}
    t = _text(_ex({"tests": {"cost": cost}})._cost_table())
    assert "$29.83 ours (+ external OpenSearch $28.43 at list price, not ours)" in t
    assert "5.64 $/h ours (+ 5.38 $/h external OpenSearch)" in t and "our hosts (+ an external domain)" in t
    assert "58.26" not in t and "11.02" not in t
    own = {"1": dict(cost["1"], os_external=False, own_usd=58.2603, own_usd_per_h=11.0237, external_os_usd=None,
                     external_os_usd_per_h=None)}
    t2 = _text(_ex({"tests": {"cost": own}})._cost_table())
    assert "$58.26" in t2 and "11.02 $/h" in t2 and "all hosts" in t2 and " ours" not in t2


# ------------------------------------------------------------------ D-258
def test_the_round_page_says_kept_and_scored(tmp_path):
    # Q11 failed in a serial unit and the answer check left it out too; Q14 failed only
    rd = _run(tmp_path, "t6", {"Q11@os": "timeout/2", "Q14@os": "timeout/2"}, queries="Q7,Q11,Q14,Q17",
              mismatch=["Q11@os"])
    t = _text(open(rd.p("report", "index.html")).read())
    assert "Kept: queries that passed the answer gate in every round (3)." in t
    assert ("Not scored because an execution failed on the engine's side in a serial latency unit (D-184; listed "
            "below, with a sensitivity reading): Q14. Not kept by the answer gate, and an execution failed as well "
            "(listed below): Q11.") in t
    assert "Scored: 2 queries." in t and "Scored: queries that passed" not in t
    assert "CH on this page: open-source ClickHouse, " in t                       # D-261
    assert json.load(open(rd.p("report", "report.json")))["overall"]["n"] == 2


def test_a_failed_query_left_out_for_another_reason_says_which():
    # D-258 with D-147 / D-250 (a changed or mixed text) and G-20 (empty answers): the reason is the one that left the
    # query out, not the answer gate
    from obench.report.build import _failed_note
    order = ["Q3", "Q9", "Q18", "Q20"]
    assert _failed_note(order, {"Q3"}, changed=["Q18"], empty=["Q20"]) == (
        "Not scored because an execution failed on the engine's side in a serial latency unit (D-184; listed below, "
        "with a sensitivity reading): Q3. Not kept by the answer gate, and an execution failed as well (listed below): "
        "Q9. Not scored because the catalog text changed since the round ran (D-147), and an execution failed as "
        "well (listed below): Q18. Not scored because the answers were empty on both systems (G-20), and an "
        "execution failed as well (listed below): Q20.")
    assert _failed_note(order, None) == ("Not scored because an execution failed on the engine's side in a serial "
                                         "latency unit (D-184; listed below, with a sensitivity reading): Q3, Q9, "
                                         "Q18, Q20.")
    assert _failed_note(["Q9"], set()) == (
        "Not kept by the answer gate, and an execution failed as well (listed below): Q9.")


def test_a_re_rendered_round_page_shows_the_ppl_text_the_run_sent():
    # D-262 with D-250: a round page rendered again with later code shows each PPL text in the form the run sent it
    from obench.report import explain
    ran = "source=obench-logs-r1 | stats dc(resource.attributes.`k8s.pod.name`) as pods"
    now = "source = ${os_logs} | stats distinct_count_approx(resource.attributes.`k8s.pod.name`) as pods"
    assert explain.as_run_ppl(now, ran) == "source = ${os_logs} | stats dc(resource.attributes.`k8s.pod.name`) as pods"
    assert explain.as_run_ppl(now, "x | stats distinct_count(y)").count("distinct_count(") == 1
    assert explain.as_run_ppl(now, now) == now and explain.as_run_ppl(now, None) == now
    assert explain.as_run_ppl("", ran) == ""


# ------------------------------------------------------------------ D-259
def test_the_title_names_the_campaigns_per_test():
    def t(*fails):
        return {"tier": "M", "ch_name": "ClickStack", "pairs": [], "view_pairs": [],
                "runs": [{"label": "A", "failures": list(fails[0])}, {"label": "B", "failures": list(fails[1])},
                         {"label": "C", "failures": list(fails[2])}]}
    s1, s2 = {"test": "TC-SER-01", "http": [503]}, {"test": "TC-SER-02", "http": [429]}
    assert C.takeaway(t([s1, s2], [s1], [s1, {"test": "TC-SER-02", "http": []}])).endswith(
        "; timed executions failed in TC-SER-01 on every campaign and in TC-SER-02 on A and C (HTTP 429, HTTP 503, "
        "timeouts)")
    assert C.takeaway(t([s1], [], [])).endswith("; timed executions failed in TC-SER-01 on A (HTTP 503)")
    assert C.takeaway(t([s1], [s2], [{"http": [503]}])).endswith(
        "; timed executions failed in TC-SER-01 on A, in TC-SER-02 on B and on C (HTTP 429, HTTP 503)")
    assert "timed executions" not in C.takeaway(t([], [], []))


def test_the_title_per_test_follows_the_d253_pair_texts():
    """D-253 and D-259 in one title: the pair texts (the D-253 tail where only the normalised interval excludes 1), then
    the failures per test. Checked against compare.ts in mission-control/src/compare-view.test.ts."""
    from test_d253_pair_title import TIER, TITLE
    runs = [dict(r, failures=f) for r, f in zip(TIER["runs"], (
        [{"test": "TC-SER-01", "http": [503]}, {"test": "TC-SER-02", "http": [429]}],
        [{"test": "TC-SER-01", "http": []}], [{"test": "TC-SER-01", "http": [503]}]))]
    assert C.takeaway(dict(TIER, runs=runs)) == TITLE + (
        "; timed executions failed in TC-SER-01 on every campaign and in TC-SER-02 on OS 3.7 (HTTP 429, HTTP 503, "
        "timeouts)")


# ------------------------------------------------------------------ D-260
def test_a_value_not_recorded_says_so():
    r = {"stack": "s", "run_id": "r", "rounds": [1], "overall": {}, "ingest": {}, "record": {}, "service_software": None}
    row = campaign._stack_rows([r])[0]
    assert "not recorded" in row and "None" not in row
    assert "OpenSearch_3_9_R1" in campaign._stack_rows([dict(r, service_software="OpenSearch_3_9_R1")])[0]
    rows = envinfo.capture_rows([("r1", {"domain": {"arn": None, "service_software": None}}),
                                 ("r2", {"domain": {"arn": "arn:aws:es:eu-west-1:123456789012:domain/d",
                                                    "service_software": "OpenSearch_3_9_R1"}})])
    assert rows[0][1:3] == ["not recorded", "not recorded"]
    assert rows[1][1:3] == ["<code>arn:aws:es:eu-west-1:123456789012:domain/d</code>", "OpenSearch_3_9_R1"]
    t = {"n": 5, "ok": 0, "errors": 5, "min": None, "max": None, "median": None, "zero": 0}
    assert evidence.timed_text("os", t) == "OS-OPT 5 runs, no row count recorded (no execution succeeded), 0 empty, " \
                                           "5 errors"
    assert evidence.timed_text("os", dict(t, min=20, max=20, median=20, errors=0)).startswith(
        "OS-OPT 5 runs, rows min 20, median 20")


# ------------------------------------------------------------------ D-261
def test_ch_is_defined_with_its_schema():
    assert concise._ch_schema({"ch_system": "cs"}) == "ClickStack schema"
    assert concise._ch_schema({"ch_system": "ch"}) == "OpenTelemetry exporter schema"


# ------------------------------------------------------------------ D-262
def test_a_round_page_is_re_rendered_when_only_its_texts_differ():
    from obench.report.campaign_tests import same_values
    old = {"overall": {"geomean": 2.38, "n": 38}, "excluded": {"failed": ["Q9", "Q23"]},
           "sensitivity": {"label": "2.48 over 42", "values": {"Q9": ["no failed TC-SER-01 execution"]}}}
    new = json.loads(json.dumps(old))
    new["sensitivity"]["values"]["Q9"] = ["no failed timed TC-SER-01 execution"]
    new["sensitivity"]["label"] = "2.48 over 42 (reworded)"
    new["ch_layout"] = {"previous": False}                   # a key later code adds
    assert same_values(old, new)
    for k, v in ((("overall", "n"), 39), (("excluded", "failed"), ["Q9"]), (("excluded", "failed"), ["Q9", "Q20"])):
        bad = json.loads(json.dumps(new))
        bad[k[0]][k[1]] = v
        assert not same_values(old, bad), k


def test_a_re_rendered_round_keeps_its_titles_and_archive_verdict(tmp_path):
    from obench.report.model import RunModel
    rd = _run(tmp_path, "t7", queries="Q7,Q11")
    rj = json.load(open(rd.p("run.json")))
    rj["plan"] = "/elsewhere/plans/p0-quick.yaml"                         # the plan file of another host
    json.dump(rj, open(rd.p("run.json"), "w"))
    unit = "r1-TC-SER-01-os"
    m0 = RunModel(rd.path, recorded_gates=True)
    step = m0.units[unit]["manifest"].get("step", unit)
    st = json.load(open(rd.p("state.json")))
    st["archive"], st["archive_enabled"] = {step: {"ok": True, "detail": "checked"}}, True
    json.dump(st, open(rd.p("state.json"), "w"))
    gp = __import__("os").path.join(m0.units[unit]["dir"], "gates.json")
    gs = [x for x in json.load(open(gp)) if x.get("gate") != "G-09"] + [
        {"gate": "G-09", "status": "n/a", "detail": "not archived yet"}]
    json.dump(gs, open(gp, "w"))
    m = RunModel(rd.path, recorded_gates=True)
    assert m.plan is None and m.test_title("TC-SER-01") not in ("", "TC-SER-01")
    assert next(x for x in m.gates(unit) if x["gate"] == "G-09")["status"] == "pass"


def test_d263_glance_names_the_scored_set():
    from obench.report.explain import _scored_set
    assert _scored_set({"merged": {"overall": {"geomean": 2.27, "n": 40}}}) == "the 40 scored queries"
    assert _scored_set({"merged": {"overall": None}}) == "the scored queries"
    assert _scored_set({}) == "the scored queries"
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "obench" / "report" / "explain.py").read_text()
    assert "Hot latency, all queries" not in src and "hot latency ratio, all queries" not in src
