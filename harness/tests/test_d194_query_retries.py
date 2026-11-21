# SPDX-License-Identifier: Apache-2.0
"""D-194: a serial execution that OS-OPT refused for its memory state (HTTP 429 native memory allocation rejected,
HTTP 500 There was internal problem at backend / RuntimeException) is sent again up to `query_retries` times (3 by
default); with retries on, G-07 tolerates only a timeout or such an answer still refused after the last retry."""
import json
import os
from types import SimpleNamespace

import pytest

from obench import gates, queryretry, serialfail
from obench.backends.base import Result
from obench.drivers import common
from obench.rundir import Requests

NATIVE = ('HTTP 429: {"error": {"reason": "Error occurred in OpenSearch engine: native memory allocation rejected: '
          'Unable to allocate buffer of size 32 due to memory limit. Current allocation: 2760191302", '
          '"type": "CircuitBreakingException"}, "status": 429}')
BACKEND = ('HTTP 500: {   "error": {     "reason": "There was internal problem at backend",     "details": "Internal '
           'error [task_id=2748812]",     "type": "RuntimeException"   },   "status": 500 }')
OTHER_429 = ('HTTP 429: {"error": {"reason": "[analytics_backend_datafusion] Failed to allocate 673646549 bytes", '
             '"type": "CircuitBreakingException"}, "status": 429}')
OS_503 = 'HTTP 503: {"error": {"reason": "lost the connection to node [n1][x]", "type": "NodeDisconnectedException"}}'
OS_TIMEOUT = "timeout: Read timed out. (read timeout=60.0)"


@pytest.mark.parametrize("status,http,err,want", [
    ("rejected", 429, NATIVE, "native_memory"), ("error", 500, BACKEND, "backend_internal"),
    ("rejected", 429, OTHER_429, None), ("error", 503, OS_503, None), ("error", 500, "HTTP 500: other", None),
    ("timeout", None, OS_TIMEOUT, None), ("ok", 200, None, None)])
def test_only_the_two_memory_answers_are_retryable(status, http, err, want):
    assert queryretry.retryable(status, http, err) == want


def test_the_limit_comes_from_the_test_then_the_env_then_three():
    assert queryretry.limit(None, None) == 3
    assert queryretry.limit({}, {"query_retries": 1}) == 1
    assert queryretry.limit({"query_retries": 0}, {"query_retries": 5}) == 0


class Be:
    system, lang = "os", "ppl"

    def __init__(self, answers):
        self.answers, self.sent = list(answers), []

    def execute(self, text, *, timeout_s, query_id, capture=False):
        self.sent.append(query_id)
        st, http, err, ms = self.answers.pop(0)
        return Result(status=st, t_start_ns=0, t_end_ns=int(ms * 1e6), http_status=http, error=err)


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(common.render, "render", lambda *a: "text")
    monkeypatch.setattr(common.time, "sleep", lambda s: None)

    def go(answers, params=None, env=None):
        rq = Requests("cli-a")
        ctx = SimpleNamespace(env=env or {}, params=params or {}, rq=rq, qid_for=lambda *a: "u:Q42:hot:k:1")
        be = Be(answers)
        res = common.execute_one(ctx, be, SimpleNamespace(id="Q42"), {}, "hot", 3, 60)
        return res, be, list(rq.rows)
    return go


def test_a_refused_execution_is_sent_again_and_records_the_last_attempt(run):
    res, be, rows = run([("rejected", 429, NATIVE, 5.0), ("error", 500, BACKEND, 7.0), ("ok", 200, None, 120.0)])
    assert res.ok and res.retries == 2 and be.sent == ["u:Q42:hot:k:1", "u:Q42:hot:k:1-r1", "u:Q42:hot:k:1-r2"]
    assert [r["purpose"] for r in rows] == ["hot_retry", "hot_retry", "hot"]
    assert rows[-1]["latency_ms"] == 120.0 and rows[-1]["retries"] == 2 and rows[-1]["query_id"] == "Q42:hot:3"
    assert rows[0]["query_id"] == "Q42:hot:3:try1" and rows[0]["retries"] is None


def test_still_refused_after_three_retries_keeps_the_last_answer(run):
    res, be, rows = run([("error", 500, BACKEND, 5.0)] * 4)
    assert res.status == "error" and res.retries == 3 and len(be.sent) == 4
    assert [r["purpose"] for r in rows] == ["hot_retry"] * 3 + ["hot"]


@pytest.mark.parametrize("answer", [("error", 503, OS_503, 5.0), ("rejected", 429, OTHER_429, 5.0),
                                    ("timeout", None, OS_TIMEOUT, 60000.0), ("ok", 200, None, 5.0)])
def test_other_answers_are_not_sent_again(run, answer):
    res, be, rows = run([answer])
    assert len(be.sent) == 1 and res.retries is None and [r["purpose"] for r in rows] == ["hot"]


def test_zero_turns_retries_off(run):
    res, be, rows = run([("error", 500, BACKEND, 5.0)], params={"query_retries": 0})
    assert len(be.sent) == 1 and res.status == "error"


def _unit(ad, rows, retries=3, typ="serial"):
    ad.mkdir(parents=True, exist_ok=True)
    rq = Requests("cli-a")
    for i, (q, purpose, st, http, err) in enumerate(rows):
        rq.add(SimpleNamespace(t_start_ns=10**9 * (i + 1), t_end_ns=10**9 * (i + 1) + 50_000_000, status=st,
                               http_status=http, n_rows=1, n_bytes=10, error=err, server_query_id=None),
               qid=q, query_id="%s:%s:%d" % (q, purpose, i), purpose=purpose, i=i)
    rq.write(str(ad / "requests.parquet"))
    man = {"type": typ, "params": {"timeout_s": 60}}
    if retries is not None:
        man["query_retries"] = retries
    (ad / "manifest.json").write_text(json.dumps(man))
    return ad, man


def test_with_retries_on_a_retryable_answer_or_a_timeout_warns(tmp_path):
    ad, man = _unit(tmp_path / "a1", [("Q1", "hot", "ok", 200, None), ("Q42", "hot_retry", "error", 500, BACKEND),
                                      ("Q42", "hot", "error", 500, BACKEND), ("Q38", "hot", "timeout", None, OS_TIMEOUT)])
    g = gates.g07(str(ad), man, {})
    assert g["status"] == "warn" and g["values"]["not_engine"] == 0 and g["values"]["engine_side"] == 2, g
    assert g["values"]["by_query"]["Q42"]["failed"] == 1          # the retried attempt is not a scored execution


@pytest.mark.parametrize("st,http,err", [("error", 503, OS_503), ("rejected", 429, OTHER_429)])
def test_with_retries_on_any_other_engine_error_fails_the_unit(tmp_path, st, http, err):
    ad, man = _unit(tmp_path / "a1", [("Q1", "hot", "ok", 200, None), ("Q7", "hot", st, http, err)])
    g = gates.g07(str(ad), man, {})
    assert g["status"] == "fail" and "not retryable, D-194" in g["detail"]


def test_a_unit_from_before_d192_keeps_the_d184_rule(tmp_path):
    ad, man = _unit(tmp_path / "a1", [("Q7", "hot", "error", 503, OS_503)], retries=None)
    assert gates.g07(str(ad), man, {})["status"] == "warn"
    assert serialfail.strict_of(man) is False


def test_a_run_with_retries_on_gates_an_engine_error_that_is_not_retryable(tmp_path):
    from test_d184_serial_failures import _run
    from obench.rundir import read_json
    rd = _run(tmp_path, "t9", {"Q11@os": "error5xx/3"}, queries="Q7,Q11,Q14")
    man = read_json(rd.p("r1-TC-SER-02-os", "manifest.json"))     # the injected 5xx lands on Q11's first run
    assert man["attempts"][-1]["status"] == "invalid"
    assert read_json(os.path.join(rd.attempt_dir("r1-TC-SER-02-os"), "manifest.json"))["query_retries"] == 3
