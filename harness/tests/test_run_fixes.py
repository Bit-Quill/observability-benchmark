# SPDX-License-Identifier: Apache-2.0
"""Requests spill, top-N approximation, G-13 join right side, remote placement."""
from obench import rules
from obench.answers import g13
from obench.backends.base import Result
from obench.remote import remote_host
from obench.rundir import Requests, read_requests


def _res(i):
    return Result(status="ok", t_start_ns=i, t_end_ns=i + 1_000_000, columns=[], rows=None, n_rows=1, n_bytes=1,
                  http_status=200, error=None, server_query_id=None)


def test_requests_spill(tmp_path):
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


def test_topn_ties_approx_with_measured_error():
    eq = {"rule": "topn_ties", "key": "n"}
    cols = ["svc", "n"]
    ch = [["a", 100], ["b", 90], ["c", 80], ["d", 70], ["e", 60]]
    os_ = [["a", 100], ["b", 88], ["c", 80], ["d", 70], ["f", 59]]
    v = rules.compare(eq, {"columns": cols, "rows": os_}, {"columns": cols, "rows": ch})
    assert v["outcome"] == "approx"
    assert v["details"]["topn_error"]["recall"] == 0.8
    far = [["x", 5], ["y", 4], ["z", 3], ["w", 2], ["v", 1]]
    assert rules.compare(eq, {"columns": cols, "rows": far}, {"columns": cols, "rows": ch})["outcome"] == "mismatch"


class _Q:
    id = "A5"


def test_g13_join_right_side():
    ok = g13(_Q(), {}, _res(0), _res(0), 10000, {"maxout": 50000, "rows": 49999})
    assert ok["status"] == "pass"
    bad = g13(_Q(), {}, _res(0), _res(0), 10000, {"maxout": 50000, "rows": 50000})
    assert bad["status"] == "fail" and "subsearch_maxout" in bad["reason"]


def test_remote_host_only_for_the_other_client():
    env = {"clients": [{"name": "cli-a", "private_dns": "a.x"}, {"name": "cli-b", "private_dns": "b.x"}],
           "_local_client": "cli-a"}
    assert remote_host(env, "cli-a") is None
    assert remote_host(env, "cli-b") == "b.x"
    assert remote_host(dict(env, remote_units=False), "cli-b") is None
    assert remote_host(dict(env, kind="fake"), "cli-b") is None


def test_any_n_empty_answers_match():
    eq = {"rule": "sorted_prefix", "key": "@timestamp", "n": 50}
    cols = ["@timestamp", "body", "row_id"]
    v = rules.compare(eq, {"columns": ["@timestamp", "attributes", "row_id"], "rows": []},
                      {"columns": cols, "rows": []}, pred={"count": 0, "fetched": {"os": None, "ch": None}})
    assert v["outcome"] == "match"
