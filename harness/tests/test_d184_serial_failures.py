# SPDX-License-Identifier: Apache-2.0
"""D-184: engine-side failures in the serial latency units are a result (the query is listed, left out of scoring
and added back in a sensitivity reading), D-185: the over-limit probe TC-SER-06, D-186: cancel on timeout, D-187:
reruns of one engine's units run one after another."""
import json
import os
from types import SimpleNamespace

import pytest

from obench import catalog, cli, conductor, gates, serialfail
from obench.backends import fake
from obench.backends.base import Result
from obench.mc import publish as P
from obench.rundir import Requests, RunDir, read_json
from obench.select import Selection

PLANS = os.path.join(catalog.REPO_ROOT, "plans")
QUICK = os.path.join(PLANS, "p0-quick.yaml")
OS_TIMEOUT = ("timeout: _HTTPSPool(host='domain.example.test', port=443): Read timed out. "
              "(read timeout=60.0)")
OS_500 = ('HTTP 500: {   "error": {     "reason": "There was internal problem at backend",     "details": "Internal '
          'error [task_id=4770325]",     "type": "RuntimeException"   },   "status": 500 }')
OS_429 = ('HTTP 429: {   "error": {     "reason": "Error occurred in OpenSearch engine: [analytics_backend_datafusion] '
          'Failed to allocate 673646549 bytes", "type": "CircuitBreakingException"}, "status": 429}')
OS_503 = ('HTTP 503: {"error": {"context": {"retryable": true}, "reason": "lost the connection to node [n1][x] '
          'mid-query; its shards [obench-spans-r1][1]", "type": "NodeDisconnectedException"}, "status": 503}')
CONN = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


def _res(t0, ms, status="ok", error=None, http=200):
    return SimpleNamespace(t_start_ns=t0, t_end_ns=t0 + int(ms * 1e6), status=status, http_status=http, n_rows=1,
                           n_bytes=10, error=error, server_query_id=None, new_conn=False, connect_ms=None)


def _unit(ad, rows, typ="serial"):
    """A serial unit attempt whose requests.parquet holds `rows`: (qid, purpose, status, http, error)."""
    ad.mkdir(parents=True, exist_ok=True)
    rq = Requests("cli-a")
    for i, (q, purpose, st, http, err) in enumerate(rows):
        rq.add(_res(10**9 * (i + 1), 60060.0 if st == "timeout" else 50.0, st, err, http), qid=q,
               query_id="%s:%s:%d" % (q, purpose, i), purpose=purpose, i=i)
    rq.write(str(ad / "requests.parquet"))
    (ad / "manifest.json").write_text(json.dumps({"type": typ, "params": {"timeout_s": 60}}))
    return ad


# ------------------------------------------------------------------ classification
@pytest.mark.parametrize("row,kind", [
    ({"status": "timeout", "http_status": None}, "timeout"),
    ({"status": "timeout", "http_status": 500}, "timeout"),            # ClickHouse TIMEOUT_EXCEEDED
    ({"status": "rejected", "http_status": 429}, "rejected"),
    ({"status": "rejected", "http_status": 500}, "rejected"),          # a circuit breaker wrapped in a 500
    ({"status": "error", "http_status": 500}, "engine_error"),
    ({"status": "error", "http_status": 503}, "engine_error"),
    ({"status": "error", "http_status": None}, None),                  # client exception: refused, reset, closed
    ({"status": "error", "http_status": 400}, None),                   # a request the engine refused as malformed
    ({"status": "weird", "http_status": 200}, None)])
def test_each_failure_is_engine_side_or_not(row, kind):
    assert serialfail.kind(row) == kind


def test_the_engine_reason_is_read_as_the_client_recorded_it():
    assert serialfail.reason({"status": "error", "error": OS_500}) == \
        "There was internal problem at backend (RuntimeException)"
    assert serialfail.reason({"status": "rejected", "error": OS_429}).startswith(
        "Error occurred in OpenSearch engine: [analytics_backend_datafusion] Failed to allocate 673646549 bytes")
    t = serialfail.reason({"status": "timeout", "error": OS_TIMEOUT})
    assert t == "no answer within 60 s (client read timeout)" and "example.test" not in t
    ch = serialfail.reason({"status": "error", "error": "HTTP 500 code 241: Code: 241. DB::Exception: Memory limit "
                                                        "exceeded: would use 9.31 GiB"})
    assert ch == "code 241: Memory limit exceeded: would use 9.31 GiB"


# ------------------------------------------------------------------ G-07, one test per failure kind
@pytest.mark.parametrize("st,http,err,kind", [("timeout", None, OS_TIMEOUT, "timeout"), ("rejected", 429, OS_429, "rejected"),
                                              ("error", 500, OS_500, "engine_error"),
                                              ("error", 503, OS_503, "engine_error")])
def test_an_engine_side_failure_warns_and_names_the_query(tmp_path, st, http, err, kind):
    rows = [("Q1", "hot", "ok", 200, None)] * 3 + [("Q38", "warmup", st, http, err), ("Q38", "hot", st, http, err),
                                                  ("Q38", "hot", "ok", 200, None)]
    ad = _unit(tmp_path / "a1", rows)
    g = gates.g07(str(ad), {"type": "serial", "params": {"timeout_s": 60}}, {})
    assert g["status"] == "warn" and g["blocking"], g
    e = g["values"]["by_query"]["Q38"]
    assert (e["failed"], e["total"], e["kinds"], e["engine"]) == (1, 2, {kind: 1}, True)   # the warm-up is not scored
    assert e["http"] == ([http] if http else [])
    assert g["values"]["engine_side"] == 1 and g["values"]["not_engine"] == 0
    assert "1 engine-side" in g["detail"] and "D-184" in g["detail"]
    ad2 = _unit(tmp_path / "f1", [("Q38", "first_run", st, http, err)], typ="first_run")
    assert gates.g07(str(ad2), {"type": "first_run"}, {})["status"] == "warn"


def test_a_failure_not_attributable_to_the_engine_still_fails_the_unit(tmp_path):
    ad = _unit(tmp_path / "a1", [("Q38", "hot", "timeout", None, OS_TIMEOUT), ("Q12", "hot", "error", None, CONN)])
    g = gates.g07(str(ad), {"type": "serial"}, {})
    assert g["status"] == "fail" and g["values"]["not_engine"] == 1 and g["values"]["engine_side"] == 1
    assert g["values"]["by_query"]["Q12"]["engine"] is False
    ad = _unit(tmp_path / "a2", [("Q38", "hot", "error", 400, "HTTP 400: bad request")])
    assert gates.g07(str(ad), {"type": "serial"}, {})["status"] == "fail"


def test_the_other_serial_types_keep_the_rule(tmp_path):
    ad = _unit(tmp_path / "a1", [("Q7", "hot", "timeout", None, OS_TIMEOUT)], typ="aa")
    g = gates.g07(str(ad), {"type": "aa"}, {})
    assert g["status"] == "fail" and "by_query" not in g["values"]


def test_a_scaling_unit_warns_on_an_engine_side_failure(tmp_path):
    """D-193: a Q42 out-of-memory answer in TC-SCL-01 warns instead of invalidating the unit and halting the round."""
    oom = 'HTTP 500: {"error": {"reason": "There was internal problem at backend", "type": "RuntimeException"}}'
    ad = _unit(tmp_path / "a1", [("Q1", "hot", "ok", 200, None), ("Q42", "hot", "error", 500, oom)], typ="scaling")
    g = gates.g07(str(ad), {"type": "scaling"}, {})
    assert g["status"] == "warn" and g["values"]["by_query"]["Q42"]["engine"] is True
    ad = _unit(tmp_path / "a2", [("Q42", "hot", "error", None, CONN)], typ="scaling")
    assert gates.g07(str(ad), {"type": "scaling"}, {})["status"] == "fail"


def test_without_failures_g07_is_as_before(tmp_path):
    ad = _unit(tmp_path / "a1", [("Q1", "hot", "ok", 200, None), ("Q1", "warmup", "rejected", 429, OS_429)])
    g = gates.g07(str(ad), {"type": "serial"}, {})
    assert g["status"] == "warn" and g["detail"] == "0 failed scored executions, 1 rejected (429/breaker)"
    assert g["values"] == {"errors": 0, "rejected": 1}


def test_mission_control_names_the_left_out_query_in_the_unit_reason(tmp_path):
    ad = _unit(tmp_path / "a1", [("Q38", "hot", "timeout", None, OS_TIMEOUT)] * 5)
    bad = P.bad_gates([gates.g07(str(ad), {"type": "serial", "params": {"timeout_s": 60}}, {})])
    assert bad[0]["excluded_queries"][0]["query"] == "Q38"
    assert P.short_cause("done", None, bad, None) == (
        "done: 1 query left out of scoring for failed executions (D-184): Q38 5/5 timeout 5, no HTTP status, "
        "no answer within 60 s (client read timeout)")


# ------------------------------------------------------------------ end to end on the fake backend
def _run(tmp_path, name, serial_fail=None, queries="Q7,Q11,Q14,Q17", query_retries=None, **faults):
    os.environ["OBENCH_BOOT"] = "300"
    cat = catalog.load()
    plan, _ = cli.load_plan(QUICK, cat)
    env = fake.fake_env()
    if query_retries is not None:
        env["query_retries"] = query_retries
    if serial_fail or faults:
        env["fake"] = dict(faults, **({"serial_fail": serial_fail} if serial_fail else {}))
    runs = str(tmp_path / "runs")
    conductor.run(plan, cat, env, Selection.from_args(only="TC-VAL-01,TC-SER-02,TC-SER-01,TC-SER-06", query=queries),
                  runs, run_id=name)
    return RunDir(runs, name)


def test_a_run_with_an_engine_side_timeout_scores_the_other_queries(tmp_path):
    rd = _run(tmp_path, "t1", {"Q14@os": "timeout/2"})          # every second execution of Q14 times out on OS-OPT
    man = read_json(rd.p("r1-TC-SER-01-os", "manifest.json"))
    assert man["attempts"][-1]["status"] == "done"
    rj = json.load(open(rd.p("report", "report.json")))
    assert rj["excluded"]["failed"] == ["Q14"] and "Q14" not in (rj["invalid_units"] or [])
    assert rj["overall"]["n"] == 3                                      # Q7, Q11, Q17
    e = rj["serial_failures"]["Q14"]
    assert {(x["test"], x["system"]) for x in e} == {("TC-SER-01", "os"), ("TC-SER-02", "os")}
    sv = rj["sensitivity"]
    assert sv["added"] == ["Q14"] and sv["overall"]["n"] == 4 and sv["headline"]["n"] == 3
    # the probe ran Q14 on both systems and measured it under 300 s: the sensitivity reading uses its median
    p_os = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-06-os"), "result.json"))
    p_cs = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-06-cs"), "result.json"))
    assert list(p_os["queries"]) == ["Q14"] and list(p_cs["queries"]) == ["Q14"] and not p_os.get("none")
    assert p_os["queries"]["Q14"]["n"] == 3 and p_os["queries"]["Q14"]["median_ms"] > 0
    assert "probe median" in sv["values"]["Q14"][0], sv
    html = open(rd.p("report", "index.html")).read()
    assert 'id="serial-failures"' in html and "Sensitivity reading" in html
    s = open(rd.p("report", "summary.md")).read()
    assert "(D-184): Q14" in s


def test_a_probe_still_over_the_limit_counts_at_the_limit_as_a_lower_bound(tmp_path):
    rd = _run(tmp_path, "t2", {"Q14@os": "timeout+probe"}, queries="Q7,Q11,Q14")
    p_os = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-06-os"), "result.json"))
    assert p_os["queries"]["Q14"]["label"] == ">300 s" and p_os["queries"]["Q14"]["over_limit"] == 3
    sv = json.load(open(rd.p("report", "report.json")))["sensitivity"]
    assert "counted at 300 s (a lower bound)" in sv["values"]["Q14"][0]


@pytest.mark.parametrize("spec", ["rejected/3", "error5xx/3"])
def test_refusals_and_engine_errors_are_left_out_and_not_probed(tmp_path, spec):
    # retries off (D-194): the fake's refusals and 5xx carry no memory reason, which would otherwise fail the unit
    rd = _run(tmp_path, "t3", {"Q11@os": spec}, queries="Q7,Q11,Q14", query_retries=0)
    rj = json.load(open(rd.p("report", "report.json")))
    assert rj["excluded"]["failed"] == ["Q11"]
    assert read_json(os.path.join(rd.attempt_dir("r1-TC-SER-06-os"), "result.json"))["none"] is True


def test_a_query_another_gate_excluded_too_is_not_added_back(tmp_path):
    rd = _run(tmp_path, "t5", {"Q11@os": "timeout/2", "Q14@os": "timeout/2"}, queries="Q7,Q11,Q14",
              mismatch=["Q11@os"])
    rj = json.load(open(rd.p("report", "report.json")))
    assert "Q11" in rj["excluded"]["answers"] and rj["excluded"]["failed"] == ["Q11", "Q14"]
    sv = rj["sensitivity"]
    assert sv["added"] == ["Q14"] and sv["other_gate"] == ["Q11"] and sv["overall"]["n"] == 2


def test_a_run_without_failures_has_the_headline_and_report_as_before(tmp_path):
    rd = _run(tmp_path, "t4", queries="Q7,Q11,Q14")
    rj = json.load(open(rd.p("report", "report.json")))
    assert "serial_failures" not in rj and "sensitivity" not in rj and "failed" not in (rj["excluded"] or {})
    assert rj["overall"]["n"] == 3
    res = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-06-os"), "result.json"))
    assert res["none"] is True and res["queries"] == {} and res["scored"] is False
    # the headline over the same queries is the same with the probe unit dropped from the run
    import shutil
    from obench.report.build import build
    shutil.rmtree(rd.p("r1-TC-SER-06-os"))
    shutil.rmtree(rd.p("r1-TC-SER-06-cs"))
    build(rd.path, str(tmp_path / "rebuilt"))
    rj2 = json.load(open(tmp_path / "rebuilt" / "report.json"))
    assert rj2["overall"] == rj["overall"] and rj2["per_query"] == rj["per_query"]


def test_the_merged_and_concise_reports_list_it_with_the_probe_and_the_sensitivity(tmp_path):
    from obench.report.campaign import build_campaign
    a = _run(tmp_path, "m1", {"Q14@os": "timeout/2"})
    b = _run(tmp_path, "m2")
    out = tmp_path / "out"
    build_campaign([a.path, b.path], str(out), name="synthetic")
    doc = json.loads((out / "campaign-report.json").read_text())
    assert doc["merged"]["common"]["ids"] == ["Q7", "Q11", "Q17"]
    assert sorted((x["run"], x["query"], x["system"], x["test"]) for x in doc["serial_failures"]) == [
        ("m1", "Q14", "os", "TC-SER-01"), ("m1", "Q14", "os", "TC-SER-02")]
    assert all(x["probe"].endswith(" ms") for x in doc["serial_failures"])
    sv = doc["merged"]["sensitivity"]
    assert sv["added"] == ["Q14"] and sv["n"] == 4 and len(sv["per_stack"]) == 2
    row = next(r for r in doc["exclusions"] if r["qid"] == "Q14")
    assert row["per_run"][0].startswith("failed executions in a serial latency unit (D-184)") and row["per_run"][1] is None
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    for html in (full, page):
        assert 'id="serial-failures"' in html and "Sensitivity reading" in html


# ------------------------------------------------------------------ D-185 probe reading
def test_the_probe_reading_ranks_an_execution_over_the_limit_above_every_measured_one():
    assert serialfail.probe_reading([100.0, 300.0, 200.0], 300)["median_ms"] == 200.0
    r = serialfail.probe_reading([100.0, None, 200.0], 300)
    assert r["median_ms"] == 200.0 and r["over_limit"] == 1
    r = serialfail.probe_reading([100.0, None, None], 300)
    assert r["median_ms"] is None and r["over"] and r["label"] == ">300 s"
    assert serialfail.probe_reading(["error", 120000.0, 130000.0], 300)["errors"] == 1


def test_the_probe_of_a_post_plan_reads_the_rounds_own_run(tmp_path):
    rd = _run(tmp_path, "pp", {"Q14@os": "timeout/2"}, queries="Q7,Q14")
    cat = catalog.load()
    plan, _ = cli.load_plan(os.path.join(PLANS, "p0-M-overlimit.yaml"), cat)
    assert [t.id for t in plan.tests] == ["TC-SER-06"]
    env = dict(fake.fake_env(), results_from=rd.path)
    conductor.run(plan, cat, env, Selection.from_args(query="Q7,Q14", reuse_load=True, round_index=1), rd.root,
                  run_id="pp-tp")
    post = RunDir(rd.root, "pp-tp")
    res = read_json(os.path.join(post.attempt_dir("r1-TC-SER-06-os"), "result.json"))
    assert list(res["queries"]) == ["Q14"] and any(x.startswith("r1-TC-SER-01-os/") for x in res["read"])


# ------------------------------------------------------------------ D-186 cancel on timeout
class _OsHttp:
    """The two calls PplBackend.cancel makes: GET /_tasks?detailed=true and POST /_tasks/<id>/_cancel."""

    def __init__(self, polls_left=2, cancel_status=200):
        self.calls, self.polls_left, self.cancel_status = [], polls_left, cancel_status

    def json(self, method, path, body=None, *, timeout_s=0, ndjson=False):
        self.calls.append((method, path))
        if method == "POST":
            return self.cancel_status, ({} if self.cancel_status == 200 else {"error": "not cancellable"})
        mine = {"n1:7": {"headers": {"X-Opaque-Id": "u:Q38:hot:k:3-9"}, "cancellable": True},
                "n2:8": {"headers": {"X-Opaque-Id": "u:Q38:hot:k:3-9"}, "parent_task_id": "n1:7"},
                "n2:9": {"headers": {"X-Opaque-Id": "other"}}}
        if self.polls_left <= 0:
            mine = {"n2:9": mine["n2:9"]}
        self.polls_left -= 1
        return 200, {"nodes": {"n1": {"tasks": mine}}}


def test_os_cancels_the_requests_own_tasks_and_waits_until_they_are_gone():
    from obench.backends.ppl import PplBackend
    h = _OsHttp(polls_left=3)
    rec = PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9", sleep=lambda s: None)
    assert [c for c in h.calls if c[0] == "POST"] == [("POST", "/_tasks/n1:7/_cancel")]     # the parent only
    assert rec["tasks"] == 2 and rec["cancelled"] == 1 and not rec["still_running"] and rec["gone_after_s"] is not None
    h = _OsHttp(polls_left=10**6, cancel_status=400)
    rec = PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9", wait_s=0, sleep=lambda s: None)
    assert rec["still_running"] and rec["refused"][0]["http_status"] == 400
    h = _OsHttp(polls_left=0)
    assert PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9")["tasks"] == 0 and not any(c[0] == "POST" for c in h.calls)


def test_an_external_domain_allows_only_the_task_cancel():
    from obench.backends.ppl import external_allowed
    assert external_allowed("POST", "/_tasks/abcDEF_-1:12345/_cancel")
    assert not external_allowed("POST", "/_tasks/_cancel?actions=*")
    assert not external_allowed("DELETE", "/_tasks/n1:7/_cancel") and not external_allowed("POST", "/_tasks")


def test_clickhouse_kills_the_query_on_every_node():
    from obench.backends.chhttp import ChBackend
    sent = []

    class H:
        hosts = ["ch1", "ch2", "ch3"]

        def post(self, sql, *, params=None, host=None, timeout_s=0, data=None):
            sent.append((host, sql))
            body = b'{"meta":[{"name":"kill_status"}],"data":[["finished"]]}' if host == "ch2" else \
                b'{"meta":[{"name":"kill_status"}],"data":[]}'
            return 200, body, {}, 0, 1, None
    rec = ChBackend({"ch": {}}, http=H(), database="db").cancel("u:Q9:hot:k:1-2")
    assert [h for h, _ in sent] == ["ch1", "ch2", "ch3"] and rec["killed"] == 1
    assert sent[0][1] == "KILL QUERY WHERE query_id = 'u:Q9:hot:k:1-2' SYNC FORMAT JSONCompact"
    assert ChBackend({"ch": {}}, http=H(), database="db").cancel("x'y")["outcome"].startswith("query id not quotable")


def test_execute_one_cancels_only_a_timeout_without_an_answer_and_records_it():
    from obench.drivers import common

    class Be:
        system, lang = "os", "ppl"

        def __init__(self, res):
            self.res, self.cancelled = res, []

        def execute(self, text, **kw):
            return self.res

        def cancel(self, qid):
            self.cancelled.append(qid)
            return {"outcome": "gone after 1.0 s", "tasks": 1}
    rq = Requests("cli-a")
    ctx = SimpleNamespace(env={}, rq=rq, qid_for=lambda *a: "u:Q38:hot:k:1-1")
    q = SimpleNamespace(id="Q38")
    orig = common.render.render
    common.render.render = lambda *a: "text"
    try:
        for st, http, n in (("timeout", None, 1), ("timeout", 500, 0), ("error", None, 0), ("ok", 200, 0)):
            be = Be(Result(status=st, t_start_ns=0, t_end_ns=10, http_status=http))
            common.execute_one(ctx, be, q, {}, "hot", 0, 60)
            assert len(be.cancelled) == n
        ctx.env = {"cancel_on_timeout": False}
        be = Be(Result(status="timeout", t_start_ns=0, t_end_ns=10))
        common.execute_one(ctx, be, q, {}, "hot", 0, 60)
        assert be.cancelled == []
    finally:
        common.render.render = orig
    rows = rq.rows
    assert json.loads(rows[0]["cancel"]) == {"outcome": "gone after 1.0 s", "tasks": 1}
    assert all(r["cancel"] is None for r in rows[1:])


# ------------------------------------------------------------------ D-187 rerun lanes
def test_a_rerun_runs_one_engines_units_one_after_another():
    from obench.campaign.rerun import lines
    out = lines("run1", ["r1-TC-SER-02-os", "r1-TC-SER-01-os", "r1-TC-SER-01-cs"], "'why'", 3)
    ln = out.splitlines()
    assert len(ln) == 2 and ln[0].startswith("(") and ln[0].endswith(") &")
    assert ln[0].index("r1-TC-SER-02-os") < ln[0].index("r1-TC-SER-01-os") and "; " in ln[0]
    assert "r1-TC-SER-01-cs" in ln[1] and ln[1].endswith("&")
    one = lines("run1", ["r1-TC-SER-01-os", "r1-TC-SER-01-cs"], "'why'", 1).splitlines()
    from obench.campaign.rerun import LINE
    assert one == [LINE.format(run="run1", unit="r1-TC-SER-01-os", reason="'why'", n=1),
                   LINE.format(run="run1", unit="r1-TC-SER-01-cs", reason="'why'", n=1)]
