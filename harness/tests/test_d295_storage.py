# SPDX-License-Identifier: Apache-2.0
"""D-295..D-298: TC-STO-01 reads every size from the engines' own statistics (obench.loaders.sizes), checks them
against each other and against the dataset, and both report views show one storage table per round; the load-end
store of os-indices.json is labelled as such; TC-WIN-01 records its failed executions and both views show its
cells."""
import json
import re
from pathlib import Path

import pytest

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.drivers import ingest
from obench.loaders import sizes
from obench.report import concise, envinfo, reused, storage
from obench.report.campaign_tests import win_cells
from obench.select import Selection

ROOT = Path(__file__).resolve().parents[2]

# ------------------------------------------------------------------ the reader on recorded responses
# Two indices of 6 primaries and 0 replicas on 3 data nodes and 3 ClickHouse shards of 1 replica: the responses
# below have the shape each API returns; the values are synthetic.
CAT = [{"index": "obench-logs-r1", "health": "green", "status": "open", "pri": "6", "rep": "0",
        "docs.count": "100000001", "docs.deleted": "0", "store.size": "20000000123",
        "pri.store.size": "20000000123", "creation.date.string": "2026-11-24T13:40:11.930Z"},
       {"index": "obench-spans-r1", "health": "green", "status": "open", "pri": "6", "rep": "0",
        "docs.count": "99000002", "docs.deleted": "0", "store.size": "10000000456",
        "pri.store.size": "10000000456", "creation.date.string": "2026-11-24T13:40:13.029Z"}]
STATS = {"indices": {"obench-logs-r1": {"primaries": {"store": {"size_in_bytes": 20000000123},
                                                      "docs": {"count": 100000001}},
                                        "total": {"store": {"size_in_bytes": 20000000123},
                                                  "docs": {"count": 100000001}, "merges": {"current": 0},
                                                  "segments": {"count": 147}}},
                     "obench-spans-r1": {"primaries": {"store": {"size_in_bytes": 10000000456},
                                                       "docs": {"count": 99000002}},
                                         "total": {"store": {"size_in_bytes": 10000000456},
                                                   "docs": {"count": 99000002}, "merges": {"current": 0},
                                                   "segments": {"count": 115}}}}}


def _segs(ix, n, total):
    return [{"index": ix, "prirep": "p", "size": str(total // n + (total % n if i == 0 else 0))} for i in range(n)]


SEGS = _segs("obench-logs-r1", 147, 19000000001) + _segs("obench-spans-r1", 115, 9500000002)
ALLOC = [{"node": "n1", "disk.indices": "10000000000", "shards": "5"},
         {"node": "n2", "disk.indices": "10000000000", "shards": "5"},
         {"node": "n3", "disk.indices": "10000426579", "shards": "5"}]          # our two indices + 426,000 B


def test_os_index_record_keeps_every_figure_exactly():
    r = sizes.os_index("obench-spans-r1", CAT, STATS, SEGS, 99000002)
    assert r["bytes"] == r["store_bytes"] == r["pri_store_bytes"] == 10000000456
    assert (r["docs_count"], r["docs_deleted"], r["pri"], r["rep"], r["health"]) == (99000002, 0, 6, 0, "green")
    assert r["creation_date"] == "2026-11-24T13:40:13.029Z"
    assert r["stats"] == {"primaries_store_bytes": 10000000456, "total_store_bytes": 10000000456,
                          "primaries_docs": 99000002, "total_docs": 99000002, "merges_current": 0,
                          "segments_count": 115}
    assert r["segments"] == {"primary": {"count": 115, "bytes": 9500000002}}
    assert "errors" not in r


def test_os_domain_lists_other_indices_and_the_allocation_sum():
    cat_all = [{"index": c["index"], "store.size": c["store.size"]} for c in CAT] + [
        {"index": ".plugins-ml-config", "store.size": "426000"}]
    d = sizes.os_domain(ALLOC, cat_all, ["obench-logs-r1", "obench-spans-r1"], {"value": None, "note": "x"})
    assert d["allocation_disk_indices_sum"] == 30000426579
    assert d["all_indices_store_sum"] == 30000000579 + 426000 == d["allocation_disk_indices_sum"]
    assert d["other_indices"] == {".plugins-ml-config": 426000}


def test_ch_table_sums_nodes_and_keeps_system_tables_beside():
    per = {"a": [74, 33000001, 3800000011, 2000000021, 30000000031, 1800000041, 0, 1500051, 115061],
           "b": [58, 33000002, 3800000012, 2000000022, 30000000032, 1800000042, 0, 1500052, 115062],
           "c": [70, 33000003, 3800000013, 2000000023, 30000000033, 1800000043, 0, 1500053, 115063]}
    tabs = {"a": [33000001, 3800000011], "b": [33000002, 3800000012], "c": [33000003, 3800000013]}
    r = sizes.ch_table("obench_r1_cs.otel_logs_local", per, tabs, 99000006)
    assert r["rows"] == r["rows_parts"] == 99000006 and r["parts"] == 202
    assert r["bytes"] == r["bytes_on_disk"] == r["tables_total_bytes"] == 11400000036
    assert r["data_uncompressed_bytes"] == 90000000096
    assert r["secondary_indices_compressed_bytes"] == 5400000126
    c = sizes.ch_cluster([[1, 1, "a"], [2, 1, "b"], [3, 1, "c"]], "obench")
    assert (c["shards"], c["replicas_per_shard"]) == (3, 1)


def test_cross_checks_pass_and_fail_with_both_values():
    dsz = {"logs": {"manifest_bytes": 10, "manifest_rows": 5, "manifest_count": 5, "files": 2, "local_bytes": 10,
                    "local_files": 2}}
    rec = {"targets": {"logs": dict(sizes.os_index("obench-logs-r1", CAT, STATS, SEGS, 5), rows=5)},
           "domain": sizes.os_domain(ALLOC, [{"index": c["index"], "store.size": c["store.size"]} for c in CAT],
                                     ["obench-logs-r1", "obench-spans-r1"], {})}
    ck = {c["check"]: c for c in sizes.checks("os", rec, dsz, {"logs": "logs"})}
    assert ck["rows equal the manifest"]["pass"]
    assert ck["_cat/indices store.size equals _stats total store"]["pass"]
    a = ck["_cat/allocation disk.indices sum equals the store of every index"]
    assert a["pass"] and a["b"] - a["a"] == -426000 and a["tolerance"] == sizes.ALLOC_TOL_BYTES
    assert ck["local Parquet files equal the manifest (logs)"]["pass"]
    dsz["logs"]["local_bytes"] = 11
    rec["targets"]["logs"]["rows"] = 4
    ck = {c["check"]: c for c in sizes.checks("os", rec, dsz, {"logs": "logs"})}
    assert not ck["rows equal the manifest"]["pass"] and (ck["rows equal the manifest"]["a"],
                                                           ck["rows equal the manifest"]["b"]) == (4, 5)
    assert not ck["local Parquet files equal the manifest (logs)"]["pass"]


def test_cloudwatch_is_best_effort():
    class Bad:
        def get_metric_statistics(self, **kw):
            raise RuntimeError("AccessDenied: not authorized to perform cloudwatch:GetMetricStatistics")
    r = sizes._cw_remote({"os": {"domain": "d"}, "region": "r", "account": "123456789012"}, client=Bad())
    assert r["value"] is None and r["note"].startswith("not readable: RuntimeError: AccessDenied")

    class Denied(Exception):
        response = {"Error": {"Code": "AccessDenied", "Message": "User: arn:aws:sts::123456789012:assumed-role/x"}}

    class Bad2:
        def get_metric_statistics(self, **kw):
            raise Denied("User: arn:aws:sts::123456789012:assumed-role/x/i-1 is not authorized")
    n = sizes._cw_remote({"os": {"domain": "d"}, "region": "r", "account": "123456789012"}, client=Bad2())["note"]
    assert n == "not readable: Denied: AccessDenied (the client role's permission)"
    assert sizes._reason(RuntimeError("arn:aws:iam::123456789012:role/r failed")) == "RuntimeError: <arn> failed"
    assert sizes._cw_remote({"os": {"external": True}})["note"].startswith("not readable: an external domain")


# ------------------------------------------------------------------ the unit on the fake backend
def _run(tmp_path, knobs=None, only="TC-STO-01"):
    cat = catalog.load()
    plan, _ = cli.load_plan(str(ROOT / "plans" / "headline-T0.yaml"), cat)
    env = fake.fake_env()
    env["fake"] = dict(knobs or {})
    r = conductor.run(plan, cat, env, Selection.from_args(only=only, round_no=1), str(tmp_path), run_id="x",
                      report=False)
    return r, tmp_path / "x"


def _res(run, sysname):
    [p] = sorted(run.glob("r1-TC-STO-01-%s/a*/result.json" % sysname))[-1:]
    return json.loads(p.read_text())


def test_fake_storage_unit_records_and_checks_every_figure(tmp_path):
    r, run = _run(tmp_path)
    for s in ("os", "cs"):
        res = _res(run, s)
        assert res["status"] == "ok" and not res["check_failures"], res.get("errors")
        assert res["raw_json"] == sizes.RAW_JSON
        for t in ("logs", "spans"):
            v = res["targets"][t]
            assert v["rows"] == res["dataset"][t]["manifest_count"] and v["bytes_per_row"] and v["ratio_vs_parquet"]
            assert v["ratio_vs_raw_json"] is None
        assert ("domain" in res) == (s == "os") and ("cluster" in res) == (s == "cs")


@pytest.mark.parametrize("knob,want", [("sto_rows_off", "rows"), ("sto_unreadable", "size not readable")])
def test_a_row_difference_or_an_unreadable_size_fails_the_unit(tmp_path, knob, want):
    r, run = _run(tmp_path, {knob: ["logs@os"]})
    res = _res(run, "os")
    assert res["status"] == "fail" and any(want in e for e in res["errors"]), res["errors"]


def test_a_failed_cross_check_is_listed_with_both_values(tmp_path):
    r, run = _run(tmp_path, {"sto_stats_differ": ["spans@os"]})
    res = _res(run, "os")
    [c] = res["check_failures"]
    assert c["target"] == "spans" and c["b"] == c["a"] + 1


# ------------------------------------------------------------------ the reports
def _units(tmp_path, knobs=None):
    r, run = _run(tmp_path, knobs)
    return [{"system": s, "round": 1, "status": "done", "result": _res(run, s)} for s in ("os", "cs")]


def test_the_storage_table_has_both_systems_and_exact_bytes(tmp_path):
    us = _units(tmp_path)
    sm = storage.summarize(us)["1"]
    b = sm["bytes"]
    os_ = {t: us[0]["result"]["targets"][t]["bytes"] for t in ("logs", "spans")}
    assert b["os_disk"] == dict(os_, total=sum(os_.values()))
    assert b["os_vs_ch"]["total"] == pytest.approx(b["os_disk"]["total"] / b["ch_disk"]["total"])
    assert sm["copies"] == {"os_replicas": 0, "ch_shards": 3, "ch_replicas_per_shard": 1}
    assert not sm["errors"] and sm["raw_json"].startswith("Raw JSON size: not measured")
    from obench.report.html import table
    h = re.sub(r"<[^>]+>", " ", storage.html({"1": sm}, table, tier="S"))
    for lab in ("Parquet (the dataset files)", "CH column data, uncompressed", "CH on disk",
                "of which secondary (text) indexes", "OS-OPT on disk", "OS-OPT / CH (on disk)",
                "Copies the bytes hold", "Raw JSON size: not measured (no exact source)", "settled"):
        assert lab in h, lab


def test_both_views_list_a_storage_error(tmp_path):
    us = _units(tmp_path, {"sto_stats_differ": ["spans@os"]})
    sm = storage.summarize(us)
    doc = {"tests": {"per_test": {"TC-STO-01": {"summary": sm}}}}
    full = storage.html(sm, __import__("obench.report.html", fromlist=["table"]).table)
    for h in (full, concise.storage_html(doc), concise.storage_errors_html(doc)):
        assert "_cat/indices store.size equals _stats total store" in h and "check failed" in h


def test_the_load_end_store_is_labelled_and_the_settled_one_shown(tmp_path):
    (tmp_path / "r1-TC-STO-01-os" / "a1").mkdir(parents=True)
    (tmp_path / "r1-TC-STO-01-os" / "a1" / "result.json").write_text(json.dumps(
        {"checks": [], "read_at": "2026-11-25T03:40:00Z", "targets": {
            "spans": {"index": "obench-spans-r1", "bytes": 10000000456, "settled": True},
            "logs": {"index": "obench-logs-r1", "bytes": 20000000123, "settled": True}}}))
    rec = {"settled_store": envinfo.settled_store(str(tmp_path))}
    c = envinfo._store_cell(rec, "obench-spans-r1", {"store_bytes": 13000000789})
    assert c.startswith("10.00 GB (TC-STO-01, read 2026-11-25T03:40:00Z)") and (
        "13.00 GB at the end of the load, before background merges finished") in c
    assert envinfo._store_cell(rec, "obench-logs-r1", {"store_bytes": 20000000123}) == \
        "20.00 GB (TC-STO-01, read 2026-11-25T03:40:00Z)"
    assert envinfo._store_cell({}, "x", {"store_bytes": 27100000000}) == \
        "27.10 GB at the end of the load, before background merges finished"
    assert envinfo.settled_store(str(tmp_path / "none")) == {}


def test_the_reused_data_statement_says_storage_is_measured():
    sc = {"runs": ["a"], "all_rounds": True, "data_from": [{"campaign": "c", "job": "j"}], "data_check": {"a": True},
          "storage": True, "no_serial": True}
    h = reused.html(sc)
    assert "Tests on loaded data (D-294)" in h and "Storage is measured on this data (TC-STO-01" in h
    assert "Ingest is not part of this campaign: it is reported by c" in h
    sc.pop("storage"), sc.pop("no_serial")
    assert "Ingest and storage are not part of this campaign: they are reported by c" in reused.html(sc)


# ------------------------------------------------------------------ TC-WIN-01
def test_window_cells_name_every_failed_or_skipped_cell():
    def cell(med, n, failed=(), skipped=None, ratio=None):
        return {"summary": {"median": med, "n": n} if n else {"n": 0}, "failed": list(failed), "skipped": skipped,
                "complete": n == 10 and not skipped, "ratio_to_first": ratio,
                "timeouts": sum(1 for f in failed if f["status"] == "timeout")}
    us = [{"system": "os", "round": 1, "status": "done", "result": {"windows": ["15m", "1h"], "warmup": 3, "iters": 10,
                                                                     "queries": {"Q7": {"15m": cell(10.0, 10),
                                                                                        "1h": cell(30.0, 9, [{"status": "timeout"}])}}}},
          {"system": "cs", "round": 1, "status": "done", "result": {"windows": ["15m", "1h"], "warmup": 3, "iters": 10,
                                                                     "queries": {"Q7": {"15m": cell(5.0, 10),
                                                                                        "1h": cell(None, 0, skipped="answer reaches the result cap (10000 rows)")}}}}]
    w = win_cells(us)
    e = w["rounds"]["1"]["Q7"]
    assert e["15m"]["os_vs_ch"] == 2.0 and e["1h"]["os_vs_ch"] is None
    assert "round 1 Q7 1h: OS-OPT 1 failed execution (timeout)" in w["problems"]
    assert "round 1 Q7 1h: CH skipped: answer reaches the result cap (10000 rows)" in w["problems"]
    doc = {"tests": {"per_test": {"TC-WIN-01": {"cells": w}}}}
    for h in (concise.window_html(doc), concise.window_errors_html(doc)):
        assert "1 failed execution (timeout)" in h and "result cap" in h


def _win_run(tmp_path, monkeypatch, knobs=None, cap_cell=None, plan="headline-T0.yaml", only="TC-WIN-01,TC-SER-01"):
    from dataclasses import replace

    from obench.drivers import serial
    seen = []
    orig = serial.execute_one

    def ex(ctx, be, q, lit, purpose, i, timeout_s, capture=False, step="", stream="", n=None):
        r = orig(ctx, be, q, lit, purpose, i, timeout_s, capture=capture, step=step, stream=stream, n=n)
        rd = __import__("obench.render").render
        seen.append((ctx.step.test.id, be.system, q.id, step, purpose, rd.literal_key(lit),
                     rd.render(q, be.system, be.lang, lit) if q.id == "Q30" else ""))
        if cap_cell and (q.id, step, be.system) == cap_cell and r.ok:
            r = replace(r, n_rows=10000)
        return r
    monkeypatch.setattr(serial, "execute_one", ex)
    from obench.drivers import common
    so = common.execute_one

    def ex2(ctx, be, q, lit, purpose, i, timeout_s, **kw):
        r = so(ctx, be, q, lit, purpose, i, timeout_s, **kw)
        seen.append((ctx.step.test.id, be.system, q.id, kw.get("step", ""), purpose,
                     __import__("obench.render").render.literal_key(lit), ""))
        return r
    monkeypatch.setattr(common, "execute_one", ex2)
    cat = catalog.load()
    p, _ = cli.load_plan(str(ROOT / "plans" / plan), cat)
    env = fake.fake_env()
    env["fake"] = dict(knobs or {})
    r = conductor.run(p, cat, env, Selection.from_args(only=only, round_no=1, reuse_load=True), str(tmp_path),
                      run_id="w", report=False)
    return r, tmp_path / "w", seen


def test_tc_win_01_runs_the_current_catalog_on_both_systems_with_windows_of_its_own(tmp_path, monkeypatch):
    r, run, seen = _win_run(tmp_path, monkeypatch)
    assert not any(p.name.startswith("r1-TC-ING-01") or "-LOAD-" in p.name for p in run.iterdir())
    win = [x for x in seen if x[0] == "TC-WIN-01"]
    assert {x[1] for x in win} == {"os", "cs"}
    assert {x[2] for x in win} == {"Q7", "Q18", "Q34", "Q30", "Q26", "Q19", "Q2", "Q11"}
    assert {x[3] for x in win} == {"15m", "1h", "6h", "24h", "7d"}
    for s in ("os", "cs"):
        lks = [x[5] for x in win if x[1] == s]
        assert len(lks) == 8 * 5 * 13 and len(set(lks)) == len(lks)          # D-94: no text repeats
        ser = {x[5] for x in seen if x[0] == "TC-SER-01" and x[1] == s}
        assert ser and not (ser & set(lks))
    # D-293's Q30 ClickHouse text is the one sent
    sent = {x[6] for x in win if x[2] == "Q30" and x[1] == "cs"}
    assert sent and all("Body ILIKE '%" in t and "lower(Body)" not in t for t in sent)
    res = json.loads(sorted(run.glob("r1-TC-WIN-01-cs/a*/result.json"))[-1].read_text())
    assert res["windows"] == ["15m", "1h", "6h", "24h", "7d"] and (res["warmup"], res["iters"]) == (3, 10)
    assert all(c["complete"] and not c["failed"] for d in res["queries"].values() for c in d.values())


def test_tc_win_01_records_time_outs_and_the_result_cap(tmp_path, monkeypatch):
    r, run, seen = _win_run(tmp_path, monkeypatch, knobs={"serial_fail": {"Q18@os": "timeout/4"}},
                            cap_cell=("Q2", "7d", "cs"), only="TC-WIN-01")
    us = []
    for s in ("os", "cs"):
        res = json.loads(sorted(run.glob("r1-TC-WIN-01-%s/a*/result.json" % s))[-1].read_text())
        us.append({"system": s, "round": 1, "status": "done", "result": res})
    o = us[0]["result"]["queries"]["Q18"]["15m"]
    assert o["timeouts"] and not o["complete"] and o["ratio_to_first"] is None
    assert all(f["status"] == "timeout" for f in o["failed"])
    c = us[1]["result"]["queries"]["Q2"]["7d"]
    assert c["skipped"] == "answer reaches the result cap (10000 rows)" and not c["hot"]
    w = win_cells(us)
    assert any(p.startswith("round 1 Q18 15m: OS-OPT") and "timeout" in p for p in w["problems"])
    assert "round 1 Q2 7d: CH skipped: answer reaches the result cap (10000 rows)" in w["problems"]
    from obench.report.campaign_tests import win_html
    for h in (win_html(w), concise.window_errors_html({"tests": {"per_test": {"TC-WIN-01": {"cells": w}}}})):
        assert "Q2 7d: CH skipped" in h and "failed execution" in h


def test_the_merged_report_shows_storage_and_windows_in_both_views(tmp_path, monkeypatch):
    r, run, seen = _win_run(tmp_path / "runs", monkeypatch, only="TC-STO-01,TC-WIN-01,TC-SER-01")
    from obench.report.campaign import build_campaign
    out = tmp_path / "out"
    build_campaign([str(run)], str(out), name="sto-S")
    doc = json.loads((out / "campaign-report.json").read_text())
    pt = doc["tests"]["per_test"]
    sm = pt["TC-STO-01"]["summary"]["1"]
    res = json.loads(sorted(run.glob("r1-TC-STO-01-os/a*/result.json"))[-1].read_text())
    assert sm["bytes"]["os_disk"]["logs"] == res["targets"]["logs"]["bytes"]          # exact bytes in the JSON
    assert pt["TC-WIN-01"]["cells"]["rounds"]["1"]["Q7"]["15m"]["os_vs_ch"]
    full, con = (out / "index.html").read_text(), (out / "concise.html").read_text()
    for h in (full, con):
        t = re.sub(r"<[^>]+>", " ", h)
        assert "OS-OPT / CH (on disk)" in t and "Raw JSON size: not measured (no exact source)" in t
        assert "of which secondary (text) indexes" in t and "Copies the bytes hold" in t
    assert 'id="storage"' in con and 'id="window"' in con and "OS-OPT x 15m" in con
    assert "OS-OPT x shortest" in full


def test_read_ch_reads_every_node_by_host_and_records_no_host_name():
    class Ch:
        hosts = ["ip-10-0-0-1.internal", "ip-10-0-0-2.internal"]
        sent = []

        def query(self, sql, host=None, timeout_s=None):
            self.sent.append((host, sql))
            if "system.parts" in sql:
                return {"rows": [[2, 5, 100, 80, 600, 10, 30, 4, 9]]}
            if "system.tables" in sql:
                return {"rows": [[5, 100]]}
            if "system.clusters" in sql:
                return {"rows": [[1, 1, "ip-10-0-0-1.internal"], [2, 1, "ip-10-0-0-2.internal"]]}
            return {"rows": [[10]]}
    ch = Ch()
    r = sizes.read_ch({"ch": {"cluster": "obench"}}, "cs", {"logs": ("db_cs", "otel_logs")}, ch=ch)
    assert [n["node"] for n in r["targets"]["logs"]["nodes"]] == ["node 1", "node 2"]
    assert {h for h, q in ch.sent if "system.parts" in q} == set(Ch.hosts)
    assert all(q.lstrip().upper().startswith("SELECT") for _, q in ch.sent)
    assert "ip-10" not in json.dumps(r) and r["cluster"] == {"cluster": "obench", "shards": 2,
                                                              "replicas_per_shard": 1, "hosts": 2}
    assert r["targets"]["logs"]["rows"] == 10 and r["targets"]["logs"]["bytes"] == 200


def test_read_os_sends_only_gets():
    sent = []

    class H:
        def json(self, method, path, timeout_s=None):
            sent.append((method, path))
            if path.startswith("/_cat/indices/"):
                return 200, CAT
            if "/_stats/" in path:
                return 200, STATS
            if path.startswith("/_cat/segments"):
                return 200, SEGS
            if path.startswith("/_cat/allocation"):
                return 200, ALLOC
            return 200, [{"index": c["index"], "store.size": c["store.size"]} for c in CAT]
    r = sizes.read_os({}, {"logs": "obench-logs-r1", "spans": "obench-spans-r1"}, http=H(),
                      count=lambda ix: 1, cw={"value": None, "note": "x"})
    # D-383: plus one _settings read per target for its compression
    assert {m for m, _ in sent} == {"GET"} and len(sent) == 7
    assert sum(1 for _, p in sent if "/_settings?" in p) == 2
    assert r["targets"]["spans"]["store_bytes"] == 10000000456
