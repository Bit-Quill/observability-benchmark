# SPDX-License-Identifier: Apache-2.0
"""D-149: a gate or comparator passes only on complete evidence. G-21 needs a complete shard response and the
merge-failure counter; the ClickHouse pair (exporter / ClickStack) and the OpenSearch SQL variant need successful
executions; G-03 needs at least one checked target and expected totals; G-17 needs its invariants record when the
unit ran them; an ingest stream whose server count failed is not verified."""
import pytest

from obench import answers, gates, rowcheck
from obench.loaders.os_bulk import merge_check
from obench.rundir import write_json


class _Stats:
    def __init__(self, shards=None, counter=True, failed=0, code=200):
        self.shards = {"total": 6, "successful": 6, "failed": 0} if shards is None else shards
        self.counter, self.failed, self.code = counter, failed, code

    def json(self, method, path, body=None, **k):
        idx = path.split("/")[1]
        m = {"total": 18, "total_time_in_millis": 190000}
        if self.counter:
            m["unreferenced_file_cleanups_performed"] = self.failed
        doc = {"indices": {idx: {"primaries": {"merges": m, "segments": {"count": 43}}}}}
        if self.shards is not False:
            doc["_shards"] = self.shards
        return self.code, doc


def test_g21_passes_on_complete_stats_and_records_the_shards():
    r = merge_check({}, ["logs", "spans"], http=_Stats())
    assert r["status"] == "pass" and r["indices"]["logs"]["shards"] == {"total": 6, "successful": 6, "failed": 0}
    assert r["indices"]["logs"]["failed_merge_cleanups"] == 0


@pytest.mark.parametrize("stats,why", [
    (_Stats(shards={"total": 6, "successful": 4, "failed": 2}), "incomplete shard response"),   # the reviewer's case
    (_Stats(shards={"total": 6, "successful": 5, "failed": 0}), "incomplete shard response"),
    (_Stats(shards=False), "_shards missing"),
    (_Stats(counter=False), "unreferenced_file_cleanups_performed missing"),
    (_Stats(failed=3), "3 of 18 merges failed"),
])
def test_g21_fails_without_complete_evidence(stats, why):
    r = merge_check({}, ["logs"], http=stats)
    assert r["status"] == "fail" and why in r["detail"], r["detail"]


def test_g21_fails_when_no_index_is_checked():
    assert merge_check({}, [], http=_Stats())["status"] == "fail"


class _Q:
    equivalence = {"rule": "exact"}
    macros = {}


def test_two_clickhouse_timeouts_never_compare_as_a_match():
    empty = {"ch": {"columns": [], "rows": []}}
    r = answers.check_ch_pair(_Q(), {}, empty, empty, "timeout", "timeout")      # the reviewer's case
    assert r["outcome"] == "error" and "ch timeout, cs timeout" in r["reason"]
    assert answers.check_ch_pair(_Q(), {}, empty, empty, "ok", "error")["outcome"] == "error"
    ok = {"ch": {"columns": ["n"], "rows": [[1]]}}
    assert answers.check_ch_pair(_Q(), {}, ok, ok, "ok", "ok")["outcome"] == "match"


def test_g03_fails_on_a_check_of_nothing(tmp_path):
    write_json(str(tmp_path / "load-check.json"), {"targets": {}})
    r = {x["gate"]: x for x in gates.evaluate(str(tmp_path), {"type": "ingest"})}["G-03"]
    assert r["status"] == "fail" and "no target" in r["detail"]
    write_json(str(tmp_path / "load-check.json"), {"targets": {"logs": {"equal": True}, "spans": {}}})
    r = {x["gate"]: x for x in gates.evaluate(str(tmp_path), {"type": "ingest"})}["G-03"]
    assert r["status"] == "fail" and "spans" in r["detail"]


def test_row_check_without_expected_totals_or_readings_fails():
    ok, diff = rowcheck.compare({"totals": {}, "groups": {}}, {"totals": {"rows": 5}, "groups": {}})
    assert not ok and diff["totals"]["error"] == "no expected totals"
    assert rowcheck.gate([])["pass"] is False
    assert rowcheck.gate([{"system": "os", "target": "logs", "equal": True}])["pass"] is True


def test_g17_fails_when_the_invariants_ran_and_recorded_nothing(tmp_path):
    write_json(str(tmp_path / "validation.json"), {"summary": {}, "invariants": None})
    r = {x["gate"]: x for x in gates.evaluate(str(tmp_path), {"type": "validate", "params": {}})}
    assert r["G-17"]["status"] == "fail"
    r = {x["gate"]: x for x in gates.evaluate(str(tmp_path), {"type": "validate", "params": {"invariants": False}})}
    assert "G-17" not in r


def test_sql_variant_is_an_error_when_clickhouse_failed():
    from types import SimpleNamespace
    from obench.drivers.validate import sql_variant_verdict
    empty = SimpleNamespace(ok=True, columns=["n"], rows=[], error=None)
    ans = {"ch": {"columns": [], "rows": []}}
    v = sql_variant_verdict(_Q(), {}, empty, {"ch": {"status": "timeout"}}, ans)
    assert v["outcome"] == "error" and "ClickHouse execution failed: timeout" in v["reason"]
    bad = SimpleNamespace(ok=False, columns=[], rows=[], error="HTTP 400")
    assert sql_variant_verdict(_Q(), {}, bad, {"ch": {"status": "ok"}}, ans) == {"outcome": "error",
                                                                                 "reason": "HTTP 400"}
    one = SimpleNamespace(ok=True, columns=["n"], rows=[[1]], error=None)
    v = sql_variant_verdict(_Q(), {}, one, {"ch": {"status": "ok"}}, {"ch": {"columns": ["n"], "rows": [[1]]}})
    assert v["outcome"] == "match"


def test_an_unverified_stream_fails():
    from obench.drivers.load import _stream_failure
    assert "not counted" in _stream_failure({"visible_rows": None, "visible_error": "TimeoutError: x"}, 100.0)
    assert _stream_failure({"visible_rows": 10, "visible_match": True, "rows": 9, "seconds": 10}, 100.0) is None
