# SPDX-License-Identifier: Apache-2.0
"""G-17 invariants: the I-1 filter selects access lines by their body prefix (D-160: the generator's logtype is
loaded on no system), and a filter matching 0 rows fails."""
import pytest

from obench.qualify import invariants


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


def test_i1_selects_access_lines_by_the_body_prefix():
    _, expr, where = invariants.CHECKS["I-1"]
    assert "startsWith(Body, 'logtype=ws:access')" in where and "LogAttributes" not in where + expr
    assert "Timestamp < toDateTime64('2026-01-08 00:00:00', 9, 'UTC') + INTERVAL 1 DAY" in where   # D-143: no stream row
    assert "logtype=ws:access" in expr                    # the body literal is unchanged


def test_all_pass_when_rows_are_checked(run):
    r, f = run({"access": 34057, "all": 100000})
    assert r["pass"] and r["invariants"]["I-1"]["rows_checked"] == 34057


def test_zero_matching_rows_fail(run):
    r, _ = run({"access": 0, "all": 100000})
    assert not r["pass"] and not r["invariants"]["I-1"]["pass"]
    assert "matched 0 rows" in r["invariants"]["I-1"]["error"] and "I-1" in r["detail"]
    r, _ = run({"access": 0, "all": 0})
    assert all(not r["invariants"][k]["pass"] for k in ("I-1", "I-2", "I-3", "I-4", "I-5"))
