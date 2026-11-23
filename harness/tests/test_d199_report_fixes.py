# SPDX-License-Identifier: Apache-2.0
"""D-199..D-206: the report fixes. Pair intervals between campaigns and a title that states only a supported
difference (D-199); our own round cost beside an external domain's list price (D-200); tails by the number of timed
executions (D-201); each round job's attempts and the superseded partial report (D-202); `<account>` filled at the
merged build (D-203); content hashes kept by their key path in the publisher (D-204); an external domain's nodes read
at run start (D-205); runs named by campaign and tier (D-206). Placeholder values only (account 123456789012)."""
import json
import math
import os

import pytest

from obench.campaign import campreport
from obench.mc import publish as P
from obench.qualify import compat
from obench.report import campaign, campaign_tests, compare as C, osident

ACCT = "123456789012"
IID = "i-%s" % "0123456789abcdef0"          # a placeholder instance id
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FX = os.path.join(ROOT, "mission-control", "src", "fixtures", "compare")


def fx(name):
    with open(os.path.join(FX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ D-199
def test_p50_log_sd_is_deterministic_and_scales_with_the_spread():
    a = [100 + (7 * j % 20) for j in range(20)]
    b = [100 + 4 * (7 * j % 20) for j in range(20)]
    sa, sb = campaign_tests.p50_log_sd(a), campaign_tests.p50_log_sd(a)
    assert sa == sb and 0 < sa < 0.1
    assert campaign_tests.p50_log_sd(b) > sa
    assert campaign_tests.p50_log_sd([5.0]) is None and campaign_tests.p50_log_sd(None) is None


def test_sec_serial_stores_p50_log_sd_beside_the_executions():
    hot = [10.0 + j % 5 for j in range(20)]
    u = {"system": "os", "round": 1, "status": "done", "result": {"queries": {"Q1": {"summary": {"p50": 12, "p90": 14, "p99": 14,
                                                                               "n": 20, "max": 14}, "hot": hot}}}}
    data = {}
    html = campaign_tests.sec_serial([u], [1], data)
    r = data["TC-SER-01"]["Q1"]["os"]["rounds"]["1"]
    assert r["p50_log_sd"] == campaign_tests.p50_log_sd(hot) and len(r["ms"]) == 20
    assert "p90 14 (n=20)" in html


def pair_docs(sd_x, sd_y, ox=100.0, oy=50.0):
    def doc(os_ms, sd):
        q = {"Q%d" % k: {"geomean": os_ms / 10, "os_ms": os_ms, "ch_ms": 10.0, "per_stack_log_sd": [sd]}
             for k in range(1, 5)}
        ser = {x: {"os": {"rounds": {"1": {"p50": os_ms, "p50_log_sd": sd}}}} for x in q}
        return {"runs": [{"run_id": "r", "rounds": [1]}], "merged": {"queries": q, "overall": {"per_stack": [1]},
                                                                    "common": {"ids": list(q)}},
                "tests": {"per_test": {"TC-SER-01": ser}}}
    return doc(ox, sd_x), doc(oy, sd_y)


def test_pair_interval_is_the_normal_approximation_over_the_common_set():
    dx, dy = pair_docs(0.1, 0.2)
    ids = ["Q1", "Q2", "Q3", "Q4"]
    p = {"os": 2.0, "normalised": 2.0}
    ci = C.pair_ci(dx, dy, ids, p)
    se = math.sqrt(4 * (0.1 ** 2 + 0.2 ** 2)) / 4
    assert ci["os_lo"] == pytest.approx(2.0 * math.exp(-C.Z95 * se))
    assert ci["normalised_hi"] == pytest.approx(2.0 * math.exp(C.Z95 * se))
    dx.pop("tests")             # a report built before D-199: no direct interval, the normalised one stays
    ci = C.pair_ci(dx, dy, ids, p)
    assert ci["os_lo"] is None and ci["normalised_lo"] is not None


def test_title_states_only_a_supported_difference():
    assert C._pair_text({"os": 0.5, "os_lo": 0.45, "os_hi": 0.55}) == ("2.0\u00d7 faster than", "")
    t = C._pair_text({"os": 1.03, "os_lo": 0.99, "os_hi": 1.07})
    assert t == ("the same within measurement spread as", " (95% CI 0.990-1.070)")      # D-215: three decimals
    assert "no interval" in C._pair_text({"os": 1.1})[1]
    m = C.compare([fx(n) for n in ("flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr")])
    t = m["tiers"][0]
    assert all(p["os_lo"] is not None and p["normalised_lo"] is not None for p in t["pairs"] if p["y"] == 0 and
               p["x"] == 2)
    assert t["spread_note"].startswith("Run-to-run spread is not measured for")


# ------------------------------------------------------------------ D-200
def test_own_cost_leaves_the_external_domain_out():
    doc = {"tests": {"cost": {"1": {"hours": 2.0, "usd_per_h": 11.0, "usd": 22.0, "sut_usd_per_h": {"os": 5.0}}}}}
    c = C.cost(doc, external=True)[0]
    assert c["own_usd_per_h"] == 6.0 and c["own_usd"] == 12.0 and c["external_os_usd"] == 10.0 and c["usd"] == 22.0
    c = C.cost(doc, external=False)[0]
    assert c["own_usd"] == 22.0 and c["external_os_usd"] is None
    from obench.report import viz
    v = viz.cost({"1": {"hours": 2.0, "usd_per_h": 11.0, "usd": 22.0, "own_usd": 12.0, "own_usd_per_h": 6.0,
                        "external_os_usd": 10.0}})
    assert "list-price estimate" in v and "not ours" in v


# ------------------------------------------------------------------ D-201
@pytest.mark.parametrize("n,want", [(150, "p99 9.5 (n=150)"), (20, "p90 8.5 (n=20)"), (5, "max of 5 10.5")])
def test_tail_by_the_number_of_executions(n, want):
    assert campaign_tests.tail_text({"n": n, "p90": 8.5, "p99": 9.5, "max": 10.5}) == want


def test_comparison_tails_carry_the_max_and_n():
    t = C.compare([fx("flv-s-os37"), fx("flv-s-os39-nomgr")])["tiers"][0]
    assert all(x["max"] >= x["p90"] and x["n_min"] == x["n_max"] == 40 for x in t["tails"][:1])
    assert t["queries"][0]["detail"][0]["os_max"] is not None


# ------------------------------------------------------------------ D-202
STATE = {"attempt": 2, "conductor_run": "stk1-c-m-a2", "run_started": "2026-01-02T02:32:35Z",
         "ended": "2026-01-02T07:53:30Z", "phase": "done",
         "aborted": [{"n": 1, "conductor_run": "stk1-c-m", "reason": "operator signal restart-c-m@t1 while halted",
                      "requested": "2026-01-02T02:13:30Z", "signal": "restart-c-m@t1", "from_phase": "halted",
                      "log_tail": "not copied", "archive": "s3://bucket/runs/stk1/aborted-1/stk1-c-m/",
                      "conductor": {"first_start": "2026-01-01T21:19:33Z", "state": "blocked_answers",
                                    "halted": {"at": "2026-01-01T23:49:30Z",
                                               "reason": "row identity (G-03) failed after the load"}}}]}


def test_attempts_from_the_campaign_state():
    a = campreport.attempts_of(STATE)
    assert [x["attempt"] for x in a] == [1, 2] and a[1]["current"] and a[1]["outcome"] == "done"
    assert a[0]["outcome"] == "halted: blocked_answers; row identity (G-03) failed after the load"
    assert a[0]["ended_by"] == "restart by restart-c-m@t1 at 2026-01-02T02:13:30Z"
    assert "log_tail" not in json.dumps(a) and "s3://" not in json.dumps(a)
    assert campreport.attempts_of({"phase": "running", "conductor_run": "x"}) == [
        {"attempt": 1, "conductor_run": "x", "start": None, "end": None, "outcome": "running", "ended_by": None,
         "auto": False, "current": True}]


def test_attempts_reach_the_run_summary_and_the_texts(tmp_path):
    p = tmp_path / "attempts.json"
    p.write_text(json.dumps({"stk1-c-m-a2": campreport.attempts_of(STATE)}))
    runs = [{"run_id": "stk1-c-m-a2"}, {"run_id": "other"}]
    campaign.add_attempts(runs, str(p))
    assert "attempts" not in runs[1]
    t = campaign.attempt_text(runs[0])
    assert t.startswith("attempt 2 of 2; attempt 1 (2026-01-01T21:19:33Z to 2026-01-01T23:49:30Z, the conductor's "
                        "halt record): halted") \
        and campaign.attempt_text(runs[1]) is None                  # D-212: no archived records here: the halt
    m = C.attempts({"runs": [dict(runs[0], rounds=[1])]})
    assert m[0]["attempt"] == 2 and m[0]["of"] == 2 and m[0]["earlier"][0]["attempt"] == 1


def test_partial_report_is_superseded_once_the_full_one_exists():
    s = P.Publisher.superseded_partials(["c-M", "c-M-partial", "c-M-partial-clickstack", "c-M-clickstack",
                                         "c-S-partial"])
    assert s == {"c-M-partial": "c-M", "c-M-partial-clickstack": "c-M-clickstack"}


# ------------------------------------------------------------------ D-203
def test_account_placeholders_are_filled_from_the_stack_env(tmp_path):
    run = tmp_path / "runs" / "stk1" / "conductor" / "stk1-c-m"
    run.mkdir(parents=True)
    env = {"account": ACCT, "region": "eu-west-1", "os": {"external": True},
           "clients": [{"instance_id": IID}],
           "role_arn": "arn:aws:iam::%s:role/obench-stk1-host" % ACCT}
    (tmp_path / "runs" / "stk1" / "env.json").write_text(json.dumps(env))
    known = campaign.account_fills([str(run)])
    txt = json.dumps({"a": "arn:aws:ec2:eu-west-1:<account>:instance/" + IID,
                      "b": "arn:aws:iam::<account>:role/obench-stk1-host"})
    out = campaign.fill_accounts(txt, known)
    assert "<account>" not in out and out.count(ACCT) == 2
    page = "<code>arn:aws:iam::&lt;account&gt;:role/obench-stk1-host</code>"
    assert ACCT in campaign.fill_accounts(page, known, html=True)
    assert campaign.account_fills([str(tmp_path / "none")]) == {}


# ------------------------------------------------------------------ D-204
DDL = "9a" * 32
SQL = "58" * 32
CID = "c0" * 32


def report_shape():
    return {"runs": [{"record": {"code_hash": "4a" * 32}}],
            "systems": {"schemas": {"ch_live": {"r1": {"nodes": [{"ddl_sha256": {"obench_r1_cs.otel_logs": DDL,
                                                                                  "obench_r1_cs.otel_traces": DDL[::-1]}}]}},
                                    "schema_files": {"clickhouse": {"clickstack": {"otel_logs.sql": SQL}}}},
                        "containers": {"id": CID}}}


def test_publisher_keeps_hashes_by_their_key_path():
    doc = report_shape()
    out = P.deny_scrub(doc)
    assert out["systems"]["schemas"]["ch_live"]["r1"]["nodes"][0]["ddl_sha256"]["obench_r1_cs.otel_traces"] == DDL[::-1]
    assert out["systems"]["schemas"]["schema_files"]["clickhouse"]["clickstack"]["otel_logs.sql"] == SQL
    assert out["systems"]["containers"]["id"] == P.REDACTED
    txt = json.dumps(doc, indent=1)
    red = object.__new__(P.Publisher).redact_report(txt)
    assert DDL in red and DDL[::-1] in red and SQL in red and CID not in red and "4a" * 32 in red
    assert P.json_hashes(txt) == {DDL, DDL[::-1], SQL, "4a" * 32}


# ------------------------------------------------------------------ D-205
class FakeHttp:
    def __init__(self, code, body):
        self.code, self.body, self.paths = code, body, []

    def json(self, method, path):
        self.paths.append(path)
        return self.code, self.body


def test_domain_nodes_from_cat_nodes():
    import datetime as dt
    body = [{"name": "b2", "node.role": "dimr", "heap.max": "31gb", "version": "3.9.0"},
            {"name": "a1", "node.role": "dimr", "heap.max": "31gb", "version": "3.9.0"},
            {"name": "c3", "node.role": "m", "heap.max": "4gb", "version": "3.9.0"}]
    h = FakeHttp(200, body)
    rec = compat.domain_nodes(h, now=dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc))
    assert h.paths == [compat.NODES_PATH] and "ip" not in compat.NODES_PATH
    assert rec["read_at"] == "2026-01-02T03:04:05Z" and rec["count"] == 3 and rec["nodes"][0]["name"] == "a1"
    assert rec["nodes"][0]["roles"] == ["data", "ingest", "cluster_manager", "remote_cluster_client"]
    nr = osident.nodes_read(rec)
    assert nr["text"] == ("3 nodes: 1 cluster_manager, 2 cluster_manager+data+ingest+remote_cluster_client; heap "
                          "max 31gb/4gb; version 3.9.0")
    assert nr["roles"]["cluster_manager"] == 3
    rows = osident.rows({"nodes_read": nr, "data_nodes": "3 x or2.4xlarge.search"})
    assert any(r[0].startswith("OpenSearch nodes, read from the domain at 2026-01-02T03:04:05Z") for r in rows)
    bad = osident.nodes_read(compat.domain_nodes(FakeHttp(403, {"error": "x"})))
    assert "did not answer" in bad["text"] and osident.nodes_read(None) is None


# ------------------------------------------------------------------ D-206
def test_runs_are_named_by_campaign_and_tier():
    assert C.unique_names(["a", "b", "a", "b"], ["S", "S", "M", "M"]) == ["a", "b", "a", "b"]
    assert C.unique_names(["a", "a", "a"], ["M", "M", "S"]) == ["a", "a (2)", "a"]
    m = C.compare([fx("flv-s-os37"), fx("flv-m-os39"), fx("flv-s-os39-nomgr")],
                  C.unique_names(["x", "x", "y"], ["S", "M", "S"]))
    assert C.title_of(m) == "Comparison: x, y"
