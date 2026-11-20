# SPDX-License-Identifier: Apache-2.0
"""D-178: (1) the OS-OPT row check counts distinct trace ids with one query, as at XS and S; when OS-OPT refuses it
for memory (a 429 or a circuit breaker, one query over a tier M index), it counts them in disjoint partitions by the
leading hex digits of the trace id, splits a refused partition by one more digit, checks that the partitions cover
every row with a trace id, and sums them, so the count stays exact. A check the target did not answer reaches
load-check.json, G-03, both report views and Mission Control with its query, HTTP status and error text. (2) Prepare
counts only an HTTP answer as an external domain refusing the cluster settings; no answer fails prepare."""
import json
from collections import Counter

import pytest

from obench import failedexec, gates, rowcheck

REFUSAL = ('HTTP 429: {"error": {"reason": "Error occurred in OpenSearch engine: native memory allocation rejected: '
           'Unable to allocate buffer", "details": "CircuitBreakingException[native memory allocation rejected]"}}')


class R:
    def __init__(self, ok, rows=None, columns=None, http_status=200, error=None):
        self.ok, self.rows, self.columns, self.http_status, self.error = ok, rows, columns, http_status, error


class FakeOs:
    """Trace ids per row; refuses (429) any trace-id query over more than `limit` distinct ids."""

    def __init__(self, ids, limit):
        self.ids, self.limit, self.sent = ids, limit, []

    def __call__(self, text, tag):
        self.sent.append(text)
        import re
        m = re.search(r"lower\(substring\((\w+), 1, (\d+)\)\) = '([0-9a-f]+)'", text)
        rows = [i for i in self.ids if i]
        if m:
            rows = [i for i in rows if i[:int(m.group(2))].lower() == m.group(3)]
        if "stats count() as rows" in text and "by" not in text:
            return R(True, [[len(rows)]], ["rows"])
        n = len(set(i.lower() for i in rows))
        if n > self.limit:
            return R(False, http_status=429, error=REFUSAL)
        if m:
            return R(True, [[n, len(rows)]], ["n", "rows"])
        return R(True, [[n]], ["n"])


def _ids(k=3000, seed=3):
    import random
    rnd = random.Random(seed)
    ids = ["%032x" % rnd.getrandbits(128) for _ in range(k)]
    ids += ids[:500] + [""] * 50 + [ids[7].upper()]            # repeats, empty ids, one in upper case
    return ids


def test_a_small_index_sends_the_single_query_as_before():
    srv = FakeOs(_ids(), limit=10 ** 9)
    single = rowcheck.os_ppl("ix", "spans")["trace_ids"]
    n, rec = rowcheck.trace_ids_os(srv, "ix", "spans", single)
    assert srv.sent == [single] and rec == {"queries": 1, "partitioned": False}
    assert n == 3000


@pytest.mark.parametrize("limit,depth", [(2000, 1), (150, 2)])
def test_a_refused_count_is_summed_over_partitions_and_stays_exact(limit, depth):
    ids = _ids()
    srv = FakeOs(ids, limit)
    n, rec = rowcheck.trace_ids_os(srv, "ix", "logs", rowcheck.os_ppl("ix", "logs")["trace_ids"])
    assert n == len(set(i.lower() for i in ids if i)) == 3000                  # exact, case as the Parquet side
    assert rec["partitioned"] and rec["rows_in_partitions"] == rec["rows_with_trace"] == len([i for i in ids if i])
    assert {len(p) for p in rec["partitions"]} == {depth}
    assert rec["single_refused"]["http_status"] == 429 and (rec["split"] != []) == (depth > 1)
    assert "traceId" in srv.sent[1] and "lower(substring(traceId, 1, 1)) = '0'" in srv.sent[1]
    keys = sorted(rec["partitions"])                                           # disjoint and complete
    assert all(not a.startswith(b) for a in keys for b in keys if a != b)


def test_an_unreadable_partition_and_an_uncovered_id_are_refused_with_the_query():
    srv = FakeOs(_ids(), limit=0)                                              # refused at every depth
    with pytest.raises(rowcheck.RowCheckUnreadable) as ei:
        rowcheck.trace_ids_os(srv, "ix", "spans", rowcheck.os_ppl("ix", "spans")["trace_ids"])
    assert ei.value.info["http_status"] == 429 and "substring(trace_id, 1, 3)" in ei.value.info["query"]
    srv = FakeOs(_ids() + ["zz" + "0" * 30], limit=2000)                       # not a hex trace id
    with pytest.raises(rowcheck.RowCheckUnreadable, match="partitions hold"):
        rowcheck.trace_ids_os(srv, "ix", "spans", rowcheck.os_ppl("ix", "spans")["trace_ids"])


def test_another_error_is_not_partitioned():
    calls = []

    def run(text, tag):
        calls.append(text)
        return R(False, http_status=400, error="HTTP 400: syntax")
    with pytest.raises(rowcheck.RowCheckUnreadable) as ei:
        rowcheck.trace_ids_os(run, "ix", "logs", "Q")
    assert len(calls) == 1 and ei.value.info == {"query": "Q", "http_status": 400, "error": "HTTP 400: syntax"}


def test_read_os_on_an_external_target_partitions_the_same_way(monkeypatch):
    ids = _ids()
    srv = FakeOs(ids, limit=2000)

    class Be:
        def __init__(self, env):
            assert env["os"]["external"]

        def execute(self, text, timeout_s, query_id):
            if "stats count() as n by span" in text or "service_name, status_code" in text:
                return R(True, [["svc", "2026-01-01", "OK", 7]], ["service_name", "day", "status_code", "n"])
            if "duration_mod_p" in text:
                return R(True, [[7, None, None, 0, 0]], ["rows", "tmin", "tmax", "duration_mod_p", "http_route"])
            return srv(text, query_id)
    monkeypatch.setattr("obench.backends.ppl.PplBackend", Be)
    got = rowcheck.read_os({"os": {"external": True, "endpoint": "https://search.example"}}, "ix", "spans")
    assert got["totals"]["trace_ids"] == 3000 and got["trace_ids_read"]["queries"] == 18


def test_g03_and_both_views_show_an_unreadable_check(tmp_path):
    ad = tmp_path / "r1-TC-ING-01-os" / "a1"
    ad.mkdir(parents=True)
    un = {"query": "source=obench-logs-r1 | where traceId != '' | stats count() as c by traceId | stats count() as n",
          "http_status": 429, "error": REFUSAL}
    (ad / "load-check.json").write_text(json.dumps({"targets": {"logs": {"equal": False, "error": "x",
                                                                         "unreadable": un},
                                                                "spans": {"equal": True}}}))
    r = gates.g03(str(ad), {"type": "ingest"}, {})
    assert r["status"] == "fail" and r["detail"].startswith("row check not readable on logs: HTTP 429: ")
    assert "native memory allocation rejected" in r["detail"]
    rc = failedexec.row_check_failures(str(ad))
    assert rc["failed"][0]["target"] == "logs" and rc["failed"][0]["http_status"] == 429
    from obench.report import campaign_tests, concise
    u = {"round": 1, "test": "TC-ING-01", "system": "os", "run": "x-m-dry-run-03-a", "status": "invalid",
         "gates_failed": ["G-03"], "row_checks_unread": rc}
    full, short = campaign_tests.rc_html([u]), concise.failed_html([u])
    for h in (full, short):
        assert 'id="row-checks-unread"' in h and "native memory allocation rejected" in h and ">429<" in h
        assert "stats count() as c by traceId" in h
    assert campaign_tests.rc_html([]) == "" and failedexec.row_check_failures(str(tmp_path)) is None


# ------------------------------------------------------------------ prepare: cluster settings on an external domain
from obench import prepare as prep  # noqa: E402


def _cs(status, ok=False):
    return {"status": status, "settings": {"a": 1}, "read_back": {"a": None}, "ok": ok}


@pytest.mark.parametrize("external", [True, False])
def test_cluster_settings_applied_pass_on_both(external):
    env = {"os": {"external": external, "endpoint": "https://search.example:443"}}
    assert prep.cluster_settings_outcome(env, _cs(200, ok=True)) == _cs(200, ok=True)


def test_an_http_refusal_on_an_external_domain_is_recorded():
    env = {"os": {"external": True, "endpoint": "https://search.example"}}
    out = prep.cluster_settings_outcome(env, _cs(403))
    assert out["refused_on_external"] is True


@pytest.mark.parametrize("st", [0, None])
def test_no_answer_from_an_external_domain_fails_prepare_naming_the_host(st):
    env = {"os": {"external": True, "endpoint": "https://user:secret@search.example:443/"}}
    with pytest.raises(RuntimeError) as ei:
        prep.cluster_settings_outcome(env, _cs(st))
    msg = str(ei.value)
    assert "no HTTP answer from search.example" in msg and "unreachable" in msg and "secret" not in msg


@pytest.mark.parametrize("st", [0, 403, 200])
def test_the_own_stack_path_is_unchanged(st):
    env = {"os": {"endpoint": "https://vpc-x.example"}}
    with pytest.raises(RuntimeError, match="OS-OPT cluster settings not applied"):
        prep.cluster_settings_outcome(env, _cs(st))


def test_an_external_domain_answering_200_but_not_applying_still_fails():
    env = {"os": {"external": True, "endpoint": "https://search.example"}}
    with pytest.raises(RuntimeError, match="not applied"):
        prep.cluster_settings_outcome(env, _cs(200))
