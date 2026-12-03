# SPDX-License-Identifier: Apache-2.0
"""Round, merged and concise reports: what they score and leave out, the tables and notes they show, and the
comparison of campaigns."""
import json
import math
import os
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml

from obench import catalog, cli, failedexec, gates, loaderrors
from obench.campaign import campreport, quickreport
from obench.catalog import REPO_ROOT
from obench.conductor import redact as env_redact
from obench.drivers import ingest
from obench.loaders.os_bulk import merge_check
from obench.mc import publish as P
from obench.report import caches as rcaches, campaign as C_campaign, campaign as campaign_report, compare as C_compare, concise, concise as C, envinfo, notes, stackspread, viz
from obench.report.build import build
from obench.report.campaign import build_campaign
from obench.report.merge import merge
from obench.rundir import REQ_SCHEMA, Requests, write_json

import compare_fixtures as CF


# ------------------------------------------------------------------ reports
T0 = 1795188500.0
EP = ("192.0.2.10:443", "192.0.2.11:443", "192.0.2.12:443")


def _recs(conn=True):
    """One OS-OPT client's records: 6 accepted logs bulks over 3 endpoint addresses, then 3 spans bulks without a
    response, all on reused connections to the first address (3 to 41 requests before)."""
    out = []
    for k in range(6):
        r = {"t": T0 + k, "lat": 0.5, "index": "obench-logs-r2", "docs": 10, "bytes": 1, "code": 200, "items_429": 0,
             "items_err": 0, "file": "logs-1.parquet", "bulk": k + 1}
        if conn:
            r.update(peer=EP[k % 3], lport=50000 + k, conn_reused=k > 2, conn_requests=max(0, k - 2),
                     conn_age_s=0.0 if k <= 2 else 2.5)
        out.append(r)
    for k, before in enumerate((3, 17, 41)):
        r = {"t": T0 + 10, "lat": 1.2, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 0, "items_429": 0,
             "items_err": 0, "file": "spans-%d.parquet" % k, "bulk": 2,
             "error": "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection "
                      "without response'))"}
        if conn:
            r.update(peer=EP[0], lport=51000 + k, conn_reused=True, conn_requests=before, conn_age_s=12.3)
        out.append(r)
    return out


def _write(cdir, conn=True):
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _recs(conn)))


def _poll(ad):
    """telemetry/os_nodes_stats.parquet of 3 data nodes and 1 cluster manager (no documents), every second."""
    rows = []
    for s in range(-8, 9):
        t = T0 + 10 + s
        for k, name in enumerate(("data-1", "data-2", "data-3", "mgr-1")):
            rows += [{"t": t, "node_id": "id%d" % k, "node": name, "metric": "http.current_open",
                      "value": float(70 - (18 if (k == 0 and s >= 0) else 0) if k < 3 else 2)},
                     {"t": t, "node_id": "id%d" % k, "node": name, "metric": "http.total_opened",
                      "value": float(1000 + (18 if (k == 0 and s > 0) else 0))},
                     {"t": t, "node_id": "id%d" % k, "node": name, "metric": "indices.docs.count",
                      "value": float(5 if k < 3 else 0)}]
    (ad / "telemetry").mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), ad / "telemetry" / "os_nodes_stats.parquet")


def _campaign(monkeypatch, conn=True, poll=True):
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            ad = run / name / "a1"
            _write(ad / "load" / "client-cli-a", conn)
            if poll:
                _poll(ad)
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)


def _sec(html):
    return html[html.index('id="load-errors"'):]


def test_the_full_report_names_the_connection_and_the_concise_one_only_counts(tmp_path, monkeypatch):
    _campaign(monkeypatch)
    out = _build(tmp_path)
    full, page = _sec((out / "index.html").read_text()), _sec((out / "concise.html").read_text())
    assert loaderrors.REQ_HEAD[-1] in full and "connection (endpoint address, local port, new or reused)" in full
    assert "192.0.2.10:443, local port 51001, reused: 17 requests before, 12.3 s old" in full
    spread = "connections of the 3 failed requests: all on 1 of 1 endpoint address, all on reused connections " \
             "(3 to 41 requests before each)"
    assert spread in full and spread in page
    assert "192.0.2." not in page and "local port" not in page
    txt = re.sub(r"<[^>]+>", " ", full)
    assert "HTTP connections of the data nodes around the load stop" in txt
    cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", full)]
    i = cells.index("data-1")
    assert cells[i:i + 3] == ["data-1", "52", "18"] and "mgr-1" not in cells
    doc = json.loads((out / "campaign-report.json").read_text())
    le = doc["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"]["2"]
    assert [n["node"] for n in le["http_at_stop"]["nodes"]] == ["data-1", "data-2", "data-3"]


def make_unit(run, name, res, status="done", typ="serial"):
    d = run / name / "a1"
    d.mkdir(parents=True)
    parts = name.split("-")
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [{
        "attempt": 1, "status": status, "gates_failed": [], "started": "2026-01-01T00:00:00Z",
        "ended": "2026-01-01T02:00:00Z"}], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": "-".join(parts[1:-1]), "params": {}}))
    (d / "result.json").write_text(json.dumps(res))


def summ(p50):
    return {"p50": p50, "p90": p50 * 1.3, "p99": p50 * 1.9, "n": 20, "max": p50 * 2.0}


def sweep_res(base, slo, knee_target=None):
    steps = [{"step": "10%", "offered_rps": base, "achieved_rps": base * 0.99, "p99_ms": slo * 0.3, "error_rate": 0.0,
              "search": "climb"},
             {"step": "20%", "offered_rps": base * 2, "achieved_rps": base * 1.98, "p99_ms": slo * 0.7,
              "error_rate": 0.0, "search": "climb"},
             {"step": "20%", "offered_rps": base * 2.01, "achieved_rps": base * 1.97, "p99_ms": slo * 0.75,
              "error_rate": 0.0, "search": "repeat"},
             {"step": "40%", "offered_rps": base * 4, "achieved_rps": base * 3.1, "p99_ms": slo * 6.0,
              "error_rate": 0.02, "search": "climb"}]
    r = {"slo_p99_ms": slo, "status": "ok", "steps": steps, "reading": {"max_rate_at_slo": base * 1.975},
         "saturation": {"label": "saturated: slo", "step_above": "40%"},
         "search": {"first_saturated_step": "40%", "first_saturated_rps": base * 4}}
    if knee_target:
        r["knee_target"] = knee_target
    return r


def main_run(tmp, rid, rnd, k):
    run = tmp / "runs" / rid
    run.mkdir(parents=True)
    (run / "versions.lock.json").write_text(json.dumps({"plan": {"name": "synthetic"}}))
    (run / "env.redacted.json").write_text(json.dumps({"prices": {"os": 4.0, "ch": 2.0, "client": 0.5},
                                                       "clients": [{}, {}]}))
    (run / "report").mkdir()
    (run / "report" / "index.html").write_text("<p>round %s</p>" % rid)
    (run / "report" / "report.json").write_text(json.dumps({
        "categories": {"lvl5": {"geomean": 2.0 * k, "lo": 1.5 * k, "hi": 2.5 * k},
                       "dash": {"geomean": 0.5 * k, "lo": 0.4 * k, "hi": 0.6 * k}},
        "overall": {"geomean": 1.0 * k, "lo": 0.9 * k, "hi": 1.1 * k},
        "per_query": {"A1": {"ratio": 2.0 * k}, "QA1": {"ratio": 0.5 * k}}}))
    for s, f in (("os", 2.0), ("ch", 1.0)):
        make_unit(run, "r%d-TC-SER-01-%s" % (rnd, s), {"queries": {"A1": {"errors": 0, "summary": summ(10.0 * f * k)},
                                                               "QA1": {"errors": 0, "summary": summ(3.0 * f * k)}}})
        make_unit(run, "r%d-TC-SER-02-%s" % (rnd, s), {"queries": {"A1": {"ms": 40.0 * f * k, "status": "ok"}}},
             typ="first_run")
        make_unit(run, "r%d-TC-ING-01-%s" % (rnd, s), {"rows": 5000, "seconds": 10.0, "rows_per_s": 500.0 * f * k,
                                                   "identity": {"t": True}, "targets": {"t": {"rows": 5000}}},
             typ="ingest")
        make_unit(run, "r%d-TC-STO-01-%s" % (rnd, s), {"targets": {"t": {"bytes": int(3e9 * f), "bytes_per_row": 30.0 * f,
                                                                    "ratio_vs_parquet": 1.5}}}, typ="storage")
        make_unit(run, "r%d-TC-CON-01-%s" % (rnd, s), sweep_res(10.0 * k / f, 1000.0), typ="sweep",
             status="invalid" if s == "os" and rnd == 2 else "done")
        make_unit(run, "r%d-TC-CON-04-%s" % (rnd, s), sweep_res(5.0 * k / f, 5000.0, {"knee_p99_ms": 5000.0,
                                                                                 "mix_p99_ms": 2000.0}), typ="sweep")
        make_unit(run, "r%d-SAT-PROBE-%s" % (rnd, s), dict(sweep_res(20.0 * k / f, 500.0), query="A1"),
             typ="saturation_probe")
        make_unit(run, "r%d-TC-DSH-01-%s" % (rnd, s), {"target_p99_ms": 2000.0, "max_users_at_target": 50, "steps": [
            {"step": "u%d" % n, "users": n, "p99_ms": 100.0 * n * f * k, "p50_ms": 50.0} for n in (10, 50, 100)]},
            typ="dashboard")
        make_unit(run, "r%d-TC-ALR-01-%s" % (rnd, s), {"target_p99_ms": 2000.0, "steps": [
            {"step": "n%d" % n, "rules": n, "p99_ms": 0.5 * n * f} for n in (250, 1000)]}, typ="alerts")
        make_unit(run, "r%d-TC-ISO-01-%s" % (rnd, s), {"cases": [{"step": "heavy%d" % n, "streams": n,
                                                             "p99_ms": 100.0 + 40.0 * n * f} for n in (0, 1, 4)]},
             typ="isolation")
        make_unit(run, "r%d-TC-WIN-01-%s" % (rnd, s), {"queries": {"A1": {w: {"summary": {"p50": 10.0 * (i + 1) * f}}
                                                                    for i, w in enumerate(viz.WINDOWS)}}},
             typ="window")
        make_unit(run, "r%d-TC-FRS-01-%s" % (rnd, s), {"lag_s": {"p50": 2.0 * f, "p90": 3.0 * f, "p99": 4.0 * f,
                                                            "max": 5.0 * f, "n": 40}, "lost": 0, "markers": 40},
             typ="freshness")
        make_unit(run, "r%d-TC-MIX-01-%s" % (rnd, s), {"step": {"p99_ms": 700.0 * f}, "reference_step": {"p99_ms": 500.0 * f}},
             typ="under_ingest")
    tp = run.parent / (rid + "-tp")
    mm = run.parent / (rid + "-mm10")
    for s, f in (("os", 2.0), ("ch", 1.0)):
        make_unit(tp, "r%d-TC-CON-05-%s" % (rnd, s), {"levels": {
            "25": {"reading": {"max_rate_at_slo": 3.0 / f}, "ingest_rows_s": 100.0},
            "50": {"reading": {"max_rate_at_slo": 1.0 / f}, "ingest_rows_s": 200.0}}}, typ="sweep_ingest")
        make_unit(mm, "r%d-TC-HOLD-01S-%s" % (rnd, s), {"holds": {"TC-CON-03S": {
            "slo_p99_ms": 10000.0, "knee_rps": 4.0, "label": "max sustained rate 4.0 req/s", "steps": [
                {"step": "h0", "offered_rps": 4.0, "windows": [{"window": i, "requests": 100, "p99_ms": 900.0 + i * f,
                                                               "error_rate": 0.0} for i in range(4)]}]}}},
             typ="hold")
        make_unit(mm, "r%d-TC-PEAK-01S-%s" % (rnd, s), {"peaks": {"TC-CON-03S": {
            "slo_p99_ms": 100000.0, "start_from": "first saturated step", "stop": "errors > 1%",
            "peak": {"achieved_rps": 7.5 / f}, "steps": [
                {"step": "p%d" % i, "offered_rps": 5.0 + i, "achieved_rps": (5.0 + i * 0.5) / f, "p99_ms": 2000.0,
                 "error_rate": 0.0} for i in range(3)]}}}, typ="peak")
    return run, tp, mm


def test_campaign_report_builds_missing_round_reports_outside_the_run_folders(tmp_path):
    import shutil
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    shutil.rmtree(a[0] / "report")                   # a run folder without a built report (read-only input)
    before = sorted(str(p.relative_to(a[0])) for p in a[0].rglob("*"))
    out = tmp_path / "out"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    assert sorted(str(p.relative_to(a[0])) for p in a[0].rglob("*")) == before
    assert (out / "rounds" / "rs-a1" / "report.json").exists()
    assert (out / "round-rs-a1.html").read_text() == (out / "rounds" / "rs-a1" / "index.html").read_text()
    assert not (out / "rounds" / "rs-b1").exists()   # a run with its own report keeps it


SCRIPT = re.compile(r"<script\b([^>]*)>")


def _build(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    for run, k in ((a[0], 1.0), (b[0], 1.5)):      # per-query medians and readings as obench.stats.compare_query writes
        rj = run / "report" / "report.json"
        d = json.loads(rj.read_text())
        for q, e in d["per_query"].items():
            e.update(os_median=20.0 * k * e["ratio"], ch_median=20.0 * k, reading="lower latency: ch")
        rj.write_text(json.dumps(d))
    out = tmp_path / "out"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    return out


def _doc():
    hw = {"os": {"count": 3, "instance_type": "or2.4xlarge.search", "masters": {"count": 3, "instance_type":
                                                                              "m7g.large.search"},
                 "ebs": {"gb": 1000, "iops": 9000, "throughput": 1000}, "replicas": 0, "engine_mode": "OPTIMIZED",
                 "endpoint": "https://vpc-obench-x-abcdefghijklmnop.us-west-2.es.amazonaws.com",
                 "role_arn": "arn:aws:iam::123456789012:role/obench-x-host"},
          "ch": {"count": 3, "data": {"gb": 1000, "iops": 9000, "throughput": 1000},
                 "hosts": [{"instance_id": "i-0abc1234def567890", "instance_type": "r8g.4xlarge",
                            "private_dns": "ip-10-1-2-3.us-west-2.compute.internal", "private_ip": "10.1.2.3"}]},
          "clients": [{"instance_id": "i-0fed9876cba543210", "instance_type": "c7g.8xlarge", "public_ip": "198.51.100.7"}] * 2,
          "region": "us-west-2", "az_id": "usw2-az2", "topology": "headline-v2"}
    ver = {"os_engine_version": "OpenSearch_3.7", "os_service_software": "OpenSearch_3_7_R20261023-P2",
           "os_version_number": "3.7.0", "ch_versions": ["26.10.5.57"], "ch_git_hashes": ["25ea79f784e1" + "0" * 28]}
    runs = [{"run_id": "s1-r%d" % i, "rounds": [i]} for i in (1, 2)]
    q = {"Q1": {"geomean": 2.0, "spread": 1.05, "per_stack": [1.95, 2.05], "n": 2, "common": True, "os_ms": 20.0,
                "ch_ms": 10.0, "per_stack_os_ms": [19.5, 20.5], "per_stack_ch_ms": [10.0, 10.0],
                "readings": ["lower latency: ch"] * 2},
         "Q2": {"geomean": 2.1, "spread": 1.1, "per_stack": [2.0, 2.2], "n": 2, "common": False, "os_ms": 30.0,
                "ch_ms": 14.0, "per_stack_os_ms": [29.0, 31.0], "per_stack_ch_ms": [14.0, 14.0],
                "readings": ["lower latency: ch"] * 2}}
    units = [{"round": r, "test": t, "system": s, "status": "done", "gates_failed": [], "run": "s1-r%d" % r}
             for r in (1, 2) for t in ("TC-SER-01", "TC-VAL-01") for s in ("os", "ch")]
    return {"runs": runs, "merged": {"queries": q, "overall": {"geomean": 2.0, "per_stack": [1.95, 2.05], "n": 1},
                                     "categories": {"lvl1": {"geomean": 2.0}}, "common": {"ids": ["Q1"], "n": 1},
                                     "ingest": {}},
            "exclusions": [{"qid": "Q2", "per_run": ["TC-VAL-02 G-20: empty answers in 5 of 12 literal sets (limit 25%)",
                                                     "TC-VAL-02 G-20: empty answers in 8 of 12 literal sets (limit 25%)"]},
                           {"qid": "Q3", "per_run": ["answer gate: TC-VAL-01 error in 3 of 3 literal sets: execution "
                                                     "failed: os error, ch ok"] * 2}],
            "tests": {"tests_ran": ["TC-VAL-01", "TC-SER-01"], "gates": {"units": units},
                      "per_test": {"TC-VAL-01": {str(r): {"counts": {"match": 2, "approx": 0, "mismatch": 0,
                                                                     "error": 1}} for r in (1, 2)}}},
            "systems": {"versions": {r["run_id"]: ver for r in runs}, "same_versions": True,
                        "hardware": {r["run_id"]: dict(hw, az_id="usw2-az%d" % (3 - r["rounds"][0])) for r in runs},
                        "datasets": {"S": {"tier": "S", "seed": 42, "generator": "obgen", "generator_version": "0.3.0",
                                           "manifest_sha256": "9fd4e319d41d" + "0" * 52,
                                           "window": {"start_ns": 1767225600000000000, "end": "2026-01-08T00:00:00Z",
                                                      "days": 7},
                                           "rows": {"logs": 1000, "spans": 900},
                                           "parquet": {"logs": {"files": 1, "bytes": 64000},
                                                       "spans": {"files": 1, "bytes": 54000}},
                                           "shape": {"users": 10, "nodes": 2, "replicas_per_service": 2,
                                                     "pod_names_total": 5, "incidents": 1},
                                           "log_formats": {"plain": 1.0}}}}}


def _wa():
    def q(qid, title, sql):
        return {"title": title, "level": 1, "data": "logs", "facts": [["What it measures", "x < y & z"],
                                                                     ["Use cases", "SRE / on-call"], ["Window", "15m (offsets 0d)"]],
                "rendered": {"round": 1, "literal_set": 0, "literals": {"svc": "<cart>"},
                             "ppl": "source = obench-logs-r1 | where body = '</pre><script>alert(1)</script>'",
                             "clickhouse_sql": sql, "clickhouse_database": "obench_r1"}}
    return {"queries": {"Q1": q("Q1", "First", "SELECT 1"), "Q2": q("Q2", "Second", "SELECT 2"),
                        "Q3": q("Q3", "Third", "SELECT 3")},
            "test_purpose": {"TC-VAL-01": {"what": "Compares answers.", "pass": "every answer matches"},
                             "TC-SER-01": {"what": "Hot latency.", "pass": "0 errors (G-07)"}},
            "tests": {"TC-VAL-01": {"title": "Answer equivalence"}, "TC-SER-01": {"title": "Serial hot latency"}}}


def test_concise_view_reads_plain_reasons_and_shows_no_host_or_account_ids():
    page = C.render(_doc(), "s-test", REPO_ROOT, _wa())
    # statuses and reasons: scored, excluded with the G-20 rounds merged into a range, not timed with the engine error
    assert 'id="lat-Q1">' in page and 'id="lat-Q2" class="dim"' in page and 'id="lat-Q3" class="dim"' in page
    assert "Too many empty answers: 5-8 of 12 literal sets returned no rows (G-20, limit 25%)." in page
    assert "OS-OPT returns an error for this query as written (TC-VAL-01)." in page
    assert ">not timed</span>" in page and ">not scored</span>" in page
    # summary: versions, hardware with the published sizes, placement per round, the dataset, the tests
    for s in ("Amazon OpenSearch Service 3.7.0 (OpenSearch_3.7), service software OpenSearch_3_7_R20261023-P2, "
              "OpenSearch Optimized engine", "ClickHouse 26.10.5.57, open source (git 25ea79f784e1)",
              "3 &times; r8g.4xlarge (16 vCPU, 128 GiB)", "round 1 in usw2-az2; round 2 in usw2-az1",
              "7 days, 2026-01-01 to 2026-01-08 (UTC)", "every round: 2 same, 0 within tolerance, 0 differ, 1 errors",
              "OS-OPT / CH 2.00× over 1 query"):
        assert s in page, s
    # nothing that names a host, instance, address, endpoint or account
    for bad in ("i-0abc1234def567890", "i-0fed9876cba543210", "10.1.2.3", "ip-10-1-2-3", "198.51.100.7",
                "123456789012", "vpc-obench", "arn:aws"):
        assert bad not in page, bad
    # query texts are escaped, not markup
    assert "<script>alert(1)" not in page and "&lt;/pre&gt;&lt;script&gt;alert(1)" in page
    assert SCRIPT.findall(page) == [""]
    # no full-report ids were given, so the page makes no deep links into it
    assert "index.html#" not in page


# ------------------------------------------------------------------ records -> summary, flag, both views, MC
T0_D176_RETRY_RULES = 1795188500.0


def write_records(cdir, items=True):
    """A client's records of one OS-OPT load: logs re-sent after out_of_memory_exception (accepted), spans with
    an engine_exception that stopped the load and a 502 re-sent once and accepted."""
    cdir.mkdir(parents=True, exist_ok=True)
    b = [{"t": T0_D176_RETRY_RULES + 1, "lat": 2.0, "index": "obench-logs-r2", "docs": 100, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 3, "failures": {"500 out_of_memory_exception": 3},
          "reason": "Unable to allocate buffer of size 131072 due to memory limit", "file": "logs-1.parquet",
          "bulk": 1},
         {"t": T0_D176_RETRY_RULES + 3, "lat": 0.5, "index": "obench-logs-r2", "docs": 3, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "logs-1.parquet", "bulk": 1, "resend": "items", "attempt": 1,
          "wait_s": 1},
         {"t": T0_D176_RETRY_RULES + 4, "lat": 0.07, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 502, "items_429": 0,
          "items_err": 0, "file": "spans-1.parquet", "bulk": 1, "attempt": 0, "outcome": "re-sent",
          "error": "Bad Gateway"},
         {"t": T0_D176_RETRY_RULES + 9, "lat": 1.0, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "spans-1.parquet", "bulk": 1, "resend": "502", "attempt": 1,
          "wait_s": 2.0},
         {"t": T0_D176_RETRY_RULES + 10, "lat": 3.3, "index": "obench-spans-r2", "docs": 60, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "items_unresolved": 2, "failures": {"500 engine_exception": 2},
          "reason": "engine closed with pending translog batches", "file": "spans-2.parquet", "bulk": 1}]
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in b))
    if items:
        it = [{"t": T0_D176_RETRY_RULES + 1, "index": "obench-logs-r2", "file": "logs-1.parquet", "bulk": 1, "item": k, "attempt": 0,
               "status": 500, "type": "out_of_memory_exception", "reason": "Unable to allocate buffer",
               "action": "re-sent"} for k in range(3)]
        it += [{"t": T0_D176_RETRY_RULES + 3, "index": "obench-logs-r2", "file": "logs-1.parquet", "bulk": 1, "item": k, "attempt": 1,
                "action": "accepted after re-send", "first": "500 out_of_memory_exception"} for k in range(3)]
        it += [{"t": T0_D176_RETRY_RULES + 10, "index": "obench-spans-r2", "file": "spans-2.parquet", "bulk": 1, "item": k,
                "attempt": 0, "status": 500, "type": "engine_exception",
                "reason": "engine closed with pending translog batches", "action": "unresolved"} for k in (4, 5)]
        (cdir / "items-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in it))


def _with_load_errors(monkeypatch):
    """The synthetic campaign of test_report_concise; round 2's OS-OPT load has the records above and a row check
    that found 2 spans more than the dataset."""
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            ad = run / name / "a1"
            write_records(ad / "load" / "client-cli-a")
            (ad / "load-check.json").write_text(json.dumps({"targets": {"spans": {"equal": False, "diff": {
                "totals.rows": {"expected": 1000, "got": 1002},
                "groups": {"differ": 1, "first": [{"group": "cart|2026-01-04|Unset", "expected": 10, "got": 12}]}}},
                "logs": {"equal": True}}}))
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)


def test_the_flag_and_every_load_error_render_in_both_views(tmp_path, monkeypatch):
    _with_load_errors(monkeypatch)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    le = doc["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"]["2"]
    ev = le["evidence"]
    assert ev == "evidence-loaderr-r2-os-rs-b1.json" and (out / ev).exists()
    rec = json.loads((out / ev).read_text())
    assert rec["per_item"] and rec["records_total"] == 10 and rec["records"][0]["utc"].startswith("2026-11-20T15:28")
    flag = "with retries: 3 items re-sent (3 500 out_of_memory_exception), 1 bulks re-sent, 4.5 s in retries"
    for html in (full, page):
        i = html.index('id="load-errors"')
        sec = html[i:]
        assert flag in sec and 'href="%s"' % ev in sec
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert "out_of_memory_exception" in cells and "engine_exception" in cells and "502" in cells
        assert "items unresolved: the load stopped" in cells and "Bad Gateway" in cells
        assert "Row check (G-03) of obench-spans-r2 differs" in re.sub(r"<[^>]+>", "", sec)
    assert flag in full[:full.index('id="load-errors"')]              # next to the round's ingest figure
    assert "[OS-OPT round 2: " + flag + "]" in page                   # on the TC-ING-01 line of the test summary


def test_d427_an_earlier_attempts_load_errors_render_in_both_views(tmp_path, monkeypatch):
    """A load unit rerun in place: attempt 1 stopped with load errors, attempt 2 (current) loaded without any; both
    views list attempt 1's errors after the current loads', and the merged report keeps them."""
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            write_records(run / name / "a1" / "load" / "client-cli-a")
            (run / name / "a2").mkdir()
            for f in ("manifest.json", "result.json"):
                (run / name / "a2" / f).write_text((run / name / "a1" / f).read_text())
            (run / name / "manifest.json").write_text(json.dumps({"attempts": [
                {"attempt": 1, "status": "invalid", "gates_failed": ["G-03"], "started": "2026-01-01T00:00:00Z",
                 "ended": "2026-01-01T01:00:00Z"},
                {"attempt": 2, "status": status, "gates_failed": [], "started": "2026-01-01T01:10:00Z",
                 "ended": "2026-01-01T02:00:00Z"}], "current": 2, "unit": name}))
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    ing = doc["tests"]["per_test"]["TC-ING-01"]["os"]
    assert "2" not in (ing.get("load_errors") or {})                           # the current attempt had none
    early = ing["load_errors_earlier"]["2"]
    assert [x["attempt"] for x in early] == [1] and early[0]["gates_failed"] == ["G-03"]
    ev = early[0]["evidence"]
    assert ev == "evidence-loaderr-r2-os-rs-b1-a1.json" and (out / ev).exists()
    for html in (full, page):
        sec = html[html.index('id="load-errors"'):]
        assert "attempt a1, 2026-01-01T00:00:00Z to 2026-01-01T01:00:00Z, failed gates G-03" in re.sub(r"<[^>]+>", "",
                                                                                                    sec)
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert "engine_exception" in cells and "out_of_memory_exception" in cells and 'href="%s"' % ev in sec


def _client_jobs(ad, override, index_settings=None, clients=("cli-a", "cli-b"), bulks=None, write_override=True):
    """D-448: an attempt's load records as the loaders write them: each client's jobs.json (with the override the
    coordinator handed it, D-447, or without one as before D-447), its request records, and the created indices."""
    for k, c in enumerate(clients):
        cd = ad / "load" / ("client-%s" % c)
        cd.mkdir(parents=True, exist_ok=True)
        ov = dict(override, **({"os_index_settings": index_settings} if index_settings else {}))
        (cd / "jobs.json").write_text(json.dumps({"jobs": [], **({"loader_override": ov}
                                                                 if write_override and ov else {})}))
        n, rs = (bulks or {}).get(c, (0, 0))
        if n:
            with open(cd / ("bulks-%d.jsonl" % (100 + k)), "w") as f:
                for i in range(n):
                    f.write(json.dumps({"t": 1.0 + i, "index": "obench-logs-r2", "docs": 10, "code": 200,
                                        "items_429": 0, "items_err": 0, "file": "f.parquet", "bulk": i + 1}) + "\n")
                for i in range(rs):
                    f.write(json.dumps({"t": 2.0 + i, "index": "obench-logs-r2", "docs": 10, "code": 502,
                                        "items_429": 0, "items_err": 0, "file": "f.parquet", "bulk": i + 1,
                                        "attempt": 0, "outcome": "re-sent", "error": "bad gateway"}) + "\n")
    if index_settings:
        (ad / "created-indices.json").write_text(json.dumps([
            {"index": ix, "created": True, "override_settings": index_settings}
            for ix in ("obench-logs-r2", "obench-spans-r2")]))


def test_d448_an_override_the_loaders_did_not_receive_is_named_as_not_applied(tmp_path, monkeypatch):
    """The shape of a rerun attempt whose loader code predates D-447: the rerun record and the load result hold the
    re-send cap, each client's jobs.json has no loader_override, and the load records show the re-sends."""
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        if name == "r2-TC-ING-01-os":
            res = dict(res, loader_setting={"os_procs": 96, "bulk_mb": 10, "os_bulk_resend_cap": 1000})
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            m = json.loads((run / name / "manifest.json").read_text())
            m["attempts"][-1]["loader_override"] = {"os_bulk_resend_cap": 1000}
            (run / name / "manifest.json").write_text(json.dumps(m))
            _client_jobs(run / name / "a1", {"os_bulk_resend_cap": 1000}, write_override=False,
                         bulks={"cli-a": (300, 0), "cli-b": (1500, 2)})
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)
    out = _build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    r2 = doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["2"]
    assert "loader_override" not in r2
    na = r2["loader_override_not_applied"]
    assert na["not_applied"] == {"os_bulk_resend_cap": 1000} and na["reason"] == "not_passed" and na["applied"] == {}
    assert na["clients"]["cli-a"]["resent"] == 0 and na["clients"]["cli-b"]["resent"] == 2
    assert na["clients"]["cli-b"]["requests"] == 1502 and na["clients"]["cli-b"]["d176_cap"] == 15
    text = ("Load settings requested for a rerun but not applied (D-448): round 2, OS-OPT: OpenSearch bulk re-send "
            "cap per client 1000 (instead of D-176's min(50, max(10, bulks sent / 100))) was requested and not "
            "applied: the loader code of that attempt did not pass it to the clients (D-447). The load ran with the "
            "D-176 re-send rule (per client min(50, max(10, bulk requests / 100))) instead. Whole-bulk re-sends the "
            "load records show: client cli-a: 0 whole-bulk re-sends of 300 bulk requests (D-176 cap at that count: "
            "10); client cli-b: 2 whole-bulk re-sends of 1,502 bulk requests (D-176 cap at that count: 15).")
    import html as H
    for f in ("index.html", "concise.html"):
        t = H.unescape(re.sub(r"<[^>]+>", "", (out / f).read_text()))
        assert text in t, f
        assert "Load settings changed for a rerun (D-437)" not in t, f
    from obench.report import campaign as rcampaign
    run = next(p for p in tmp_path.rglob("r2-TC-ING-01-os") if (p / "a1" / "load").is_dir()).parent
    st = rcampaign.load_override_state(str(run), "os", 2, json.loads((run / "r2-TC-ING-01-os" / "a1" /
                                                                       "result.json").read_text()))
    assert st["not_applied"] == {"os_bulk_resend_cap": 1000} and st["applied"] == {}
    assert rcampaign.load_override_state(str(run), "os", 1, {}) is None
    row = rcampaign._stack_rows([{"overall": {}, "record": {"loader_setting": {"os_procs": 96, "bulk_mb": 10}},
                                  "stack": "s1", "run_id": "rs-b1", "rounds": [2], "ingest": {},
                                  "service_software": None, "invalid_units": [],
                                  "load_overrides_not_applied": {"os|2": {"os_bulk_resend_cap": 1000}}}])[0]
    cell = H.unescape(next(c for c in row if isinstance(c, str) and "os_procs" in c))
    assert "requested for a rerun's load, not applied, the load ran with the setting above (D-448): OS-OPT round 2: " \
           "OpenSearch bulk re-send cap per client 1000" in cell and "applied to a rerun's load" not in cell


def test_d437_a_loads_setting_override_is_named_in_both_views(tmp_path, monkeypatch):
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        if name == "r2-TC-ING-01-os":
            res = dict(res, loader_setting={"os_procs": 96, "bulk_mb": 10, "os_bulk_resend_cap": 1000})
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":       # D-448: the clients' own record shows the loaders received it (D-447)
            _client_jobs(run / name / "a1", {"os_bulk_resend_cap": 1000})
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)
    out = _build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    assert doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["2"]["loader_override"] == {"os_bulk_resend_cap": 1000}
    for f in ("index.html", "concise.html"):
        t = re.sub(r"<[^>]+>", "", (out / f).read_text())
        assert "Load settings changed for a rerun (D-437): round 2, OS-OPT: OpenSearch bulk re-send cap per client " \
               "1000" in t, f


def test_d446_bulk_size_and_index_settings_are_named_in_both_views(tmp_path, monkeypatch):
    orig = make_unit
    ov = {"os_bulk_mb": 16, "os_bulk_resend_cap": 1000, "os_index_settings": {
        "index.append_only.enabled": "true", "index.translog.batch_append.max_operations": "50000",
        "index.translog.batch_append.max_size": "16mb"}}

    def unit(run, name, res, status="done", typ="serial"):
        if name == "r2-TC-ING-01-os":
            res = dict(res, loader_setting={"os_procs": 96, "bulk_mb": 10, **ov})
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":       # D-448: the clients' and the created indices' own records
            _client_jobs(run / name / "a1", {k: v for k, v in ov.items() if k != "os_index_settings"},
                         index_settings=ov["os_index_settings"])
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)
    out = _build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    assert doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["2"]["loader_override"] == ov
    assert doc["tests"]["per_test"]["TC-STO-01"]["append_only"] == [["os", 2]]
    note = ("Load settings changed for a rerun (D-437): round 2, OS-OPT: OpenSearch bulk size 16 MB (instead of the "
            "job's); OpenSearch bulk re-send cap per client 1000 (instead of D-176's min(50, max(10, bulks sent / "
            "100))); index settings added to every index the load created: index.append_only.enabled = true, "
            "index.translog.batch_append.max_operations = 50000, index.translog.batch_append.max_size = 16mb")
    import html as H
    for f in ("index.html", "concise.html"):
        t = H.unescape(re.sub(r"<[^>]+>", "", (out / f).read_text()))
        assert note in t, f
    full = H.unescape(re.sub(r"<[^>]+>", "", (out / "index.html").read_text()))
    assert "Append-only indices (D-446): round 2, OS-OPT ran with index.append_only.enabled true" in full
    from obench.report import campaign as rcampaign
    row = rcampaign._stack_rows([{"overall": {}, "record": {"loader_setting": {"os_procs": 96, "bulk_mb": 10}},
                                  "stack": "s1", "run_id": "rs-b1", "rounds": [2], "ingest": {},
                                  "service_software": None, "invalid_units": [], "load_overrides": {"os|2": ov}}])[0]
    cell = H.unescape(next(c for c in row if isinstance(c, str) and "os_procs" in c))
    assert cell.startswith("bulk_mb 10; os_procs 96; applied to a rerun's load (D-437, D-446): OS-OPT round 2: "
                           "OpenSearch bulk size 16 MB"), cell
    assert "index.translog.batch_append.max_size = 16mb" in cell

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
ACCT = "123456789012"


def test_env_redacted_keeps_account_ids_and_drops_secrets():
    env = {"account": ACCT, "bucket": "obench-%s" % ACCT, "role_arn": "arn:aws:iam::%s:role/r" % ACCT,
           "os": {"password": "p", "domain": "d"}}
    out = env_redact(env)
    assert out == dict(env, os={"password": "<redacted>", "domain": "d"})          # D-191


@pytest.fixture(scope="module")
def two_groups(tmp_path_factory, w1_run, w1_run2):
    """Two conductor runs of one tier as two groups: g0 the short W1 run, g1 the full one."""
    runs = tmp_path_factory.mktemp("qruns")
    shutil.copytree(w1_run2, runs / "g0")
    shutil.copytree(w1_run, runs / "g1")
    # account ids as the live evidence carries them
    g0, g1 = runs / "g0", runs / "g1"
    e = json.loads((g0 / "env.redacted.json").read_text())
    e.update(account=ACCT, data_bucket="obench-data-%s" % ACCT, role_arn="arn:aws:iam::%s:role/x" % ACCT)
    (g0 / "env.redacted.json").write_text(json.dumps(e))
    ad = g1 / "r1-TC-CON-01-os" / "a1"
    (ad / "health-before.json").write_text(json.dumps({"health": {"cluster_name": "%s:obench-x" % ACCT}}))
    r = json.loads((ad / "result.json").read_text())
    r["note"] = "archived to s3://obench-data-%s/runs/x/" % ACCT
    (ad / "result.json").write_text(json.dumps(r))
    return str(runs)


def _groups(runs):
    return [{"id": "xs-g0", "stack": "A", "conductor_run": "g0", "run_dir": os.path.join(runs, "g0")},
            {"id": "xs-g1", "stack": "D", "conductor_run": "g1", "run_dir": os.path.join(runs, "g1")}]


def test_merged_full_report(two_groups, tmp_path):
    md = str(tmp_path / "merged")
    m = merge(md, "XS", _groups(two_groups), QUICK, known=[ACCT])
    o = m["origins"]
    assert o["r1-TC-CON-01-os"]["stack"] == "D" and o["r1-TC-ING-01-os"]["stack"] == "D"
    assert o["r1-TC-SER-01-os"]["group"] == "xs-g0" and o["r1-TC-SER-01-os"]["also"][0]["group"] == "xs-g1"
    out = str(tmp_path / "out")
    build(md, out, known_accounts=[ACCT])
    html = open(os.path.join(out, "index.html")).read()
    for a in ('id="summary"', 'id="queries"', 'id="sweeps"', 'id="ingest"', 'id="answers"', 'id="validity"',
              'id="method"', 'id="origins"', 'id="q-Q7"', 'id="t-TC-CON-01"', 'id="t-TC-ING-01"', "<svg",
              "QUICK MODE: functional check", "Where each unit ran", "conductor runs of tier XS"):
        assert a in html, a
    assert "r1-TC-ING-01-os</a> <span class=\"note\">(D)</span>" in html
    for root, _, files in os.walk(str(tmp_path)):
        for f in files:
            txt = open(os.path.join(root, f), errors="replace").read()
            assert not re.search(r"[a-z]{2}-[a-z]+-\d:(?:<account>|&lt;account&gt;):", txt), os.path.join(root, f)    # D-191


def test_quickreport_failure_is_reported(tmp_path):
    task = {"www": str(tmp_path / "www"), "work": str(tmp_path / "w"), "run_label": "run-1",
            "tiers": {"S": [{"id": "s-g0", "stack": "C", "conductor_run": "x", "local_dir": str(tmp_path / "nope")}]}}
    (tmp_path / "t.json").write_text(json.dumps(task))
    assert quickreport.main([str(tmp_path / "t.json")]) == 1
    prog = json.loads((tmp_path / "w" / "progress.json").read_text())
    assert prog["state"] == "failed" and prog["step"] == "merging" and "no run directory" in prog["error"]
    assert not (tmp_path / "www" / "quick-S").exists()


def test_merged_events_are_in_time_order(two_groups, tmp_path):
    import shutil
    runs = tmp_path / "runs"
    shutil.copytree(two_groups, runs)
    # group g0's events happen a day after g1's: the merged events.jsonl follows `ts`, not the group order
    p = runs / "g0" / "events.jsonl"
    evs = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    assert evs and all(e.get("ts") for e in evs)
    p.write_text("".join(json.dumps(dict(e, ts="2099" + e["ts"][4:])) + "\n" for e in evs))
    md = str(tmp_path / "merged")
    merge(md, "XS", _groups(str(runs)), QUICK, known=[ACCT])
    out = [json.loads(x) for x in Path(md, "events.jsonl").read_text().splitlines()]
    ts = [e["ts"] for e in out]
    assert ts == sorted(ts) and out[0]["group"] == "xs-g1" and out[-1]["group"] == "xs-g0"


WALL0 = 1795182719_962233856           # 2026-11-20T13:51:59.962Z
MONO0 = 24249_587452277
ERR = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


class Clock:
    def now_ns(self):
        return MONO0

    def wall_s(self):
        return WALL0 / 1e9


def _res(t0, ms, status="ok", error=None, new_conn=False, http=None):
    return SimpleNamespace(t_start_ns=t0, t_end_ns=t0 + int(ms * 1e6), status=status, http_status=http, n_rows=1,
                           n_bytes=10, error=error, server_query_id=None, new_conn=new_conn, connect_ms=None)


def serial_unit(ad, anchored=True):
    """A serial unit: Q1 hot runs ok, then Q38 hot #15 failed on cli-b 558.185 s after the unit started."""
    ad.mkdir(parents=True, exist_ok=True)
    rq = Requests("cli-b")
    rq.add(_res(MONO0, 50.0), qid="Q1", query_id="Q1:warmup:0", purpose="warmup", i=0)
    rq.add(_res(MONO0 + 10**9, 50.0), qid="Q1", query_id="Q1:hot:0", purpose="hot", i=0)
    rq.add(_res(MONO0 + 558_185_000_000, 6080.897646, "error", ERR), qid="Q38", query_id="Q38:hot:15", purpose="hot",
           i=15)
    p = str(ad / "requests.parquet")
    if anchored:
        rq.write(p, clock=Clock())
    else:                                      # a file written before D-173: no clock pair
        pq.write_table(pa.Table.from_pylist(rq.rows, schema=REQ_SCHEMA), p)
    (ad / "manifest.json").write_text(json.dumps({"type": "serial", "test": "TC-SER-01"}))
    return ad


def test_error_class_status_and_redaction():
    assert failedexec.error_class(ERR) == "RemoteDisconnected"
    assert failedexec.error_class("timeout: read timed out (60 s)") == "timeout"
    assert failedexec.error_class("http 502: Bad Gateway") == "http 502"
    assert failedexec.error_class("ReadTimeout(HTTPSConnectionPool(...))") == "ReadTimeout"
    rec = failedexec.records([{"qid": "Q2", "purpose": "hot", "iter": 3, "status": "error", "t_start_ns": 5,
                               "latency_ms": 12.0, "http_status": 502, "new_conn": True, "client": "cli-a",
                               "error": "http 502: from vpc-x.us-west-2.es.amazonaws.com at 198.51.100.7 acct "
                                        "arn:aws:iam::111122223333:role/x"}], None, 5)[0]
    assert rec["connection"] == "new" and rec["http_status"] == 502
    assert "amazonaws.com" not in rec["error"] and "198.51.100.7" not in rec["error"] and ":role/x" in rec["error"]
    assert rec["line"].endswith("new connection; HTTP 502")


def test_mission_control_names_the_failed_execution_in_the_unit_reason(tmp_path):
    ad = serial_unit(tmp_path / "a1")
    g = gates.g07(str(ad), {"type": "serial"}, {})
    bad = P.bad_gates([g])
    assert bad[0]["failed_total"] == 1 and bad[0]["failed_executions"][0]["query"] == "Q38"
    assert P.short_cause("invalid", None, bad, None) == (
        "invalid: gate G-07 Errors fail: 1 failed execution, first: Q38 hot #15 on cli-b at 2026-11-20T14:01:18.147Z, "
        "failed after 6,080.9 ms: connection RemoteDisconnected (Remote end closed connection without response); "
        "reused connection; no HTTP status")
    old = [{"gate": "G-07", "status": "fail", "title": "Errors", "values": {"errors": 1, "rejected": 0}}]
    assert P.short_cause("invalid", None, P.bad_gates(old), None) == "invalid: gate G-07 Errors fail"   # as before


def _run(rid, ratios, scored, excluded=None, boots=None, own=None, empty=()):
    """excluded: {query: the gate's reason} for the queries the answer gate left out; empty: the G-20 ones."""
    excluded = excluded or {}
    return {"run_id": rid, "per_query": {q: {"ratio": r} for q, r in ratios.items()}, "scored_ids": scored,
            "excluded": {"answers": sorted(excluded), "empty": list(empty)},
            "exclusion_reasons": dict(excluded), "_boots": boots or {}, "overall": own, "categories": {},
            "ingest": {"os": {"rows_per_s": 1.0}, "ch": {"rows_per_s": 1.0}}}


def _g(v):
    return math.exp(sum(math.log(x) for x in v) / len(v))


def test_merged_figures_use_the_queries_every_round_kept():
    ratios = {"Q1": 2.0, "Q3": 1.0, "Q5": 4.0}
    a = _run("a", ratios, ["Q1", "Q3", "Q5"], own={"geomean": _g([2.0, 1.0, 4.0]), "n": 3})
    b = _run("b", dict(ratios, Q5=5.0), ["Q1", "Q3"], {"Q5": "TC-VAL-01 mismatch in 1 of 3 literal sets: p95"},
             own={"geomean": _g([2.0, 1.0]), "n": 2})
    c = _run("c", dict(ratios, Q3=1.5), ["Q1", "Q3", "Q5"], own={"geomean": _g([2.0, 1.5, 4.0]), "n": 3})
    mg = C_campaign.merge([a, b, c])
    assert mg["common"]["ids"] == ["Q1", "Q3"]
    per = [_g([2.0, 1.0]), _g([2.0, 1.0]), _g([2.0, 1.5])]
    assert all(abs(x - y) < 1e-12 for x, y in zip(mg["overall"]["per_stack"], per))
    assert abs(mg["overall"]["geomean"] - _g(per)) < 1e-12
    assert abs(mg["overall"]["spread"] - per[2] / per[0]) < 1e-12
    # each round's own-set figure is kept beside the merged one, not merged
    assert mg["overall"]["per_stack_own"] == [a["overall"]["geomean"], b["overall"]["geomean"], c["overall"]["geomean"]]
    assert mg["overall"]["n_own"] == [3, 2, 3] and mg["overall"]["n"] == 2
    # per category: the catalog's categories of the common queries only
    from obench.report import categories as CATS
    for k, v in mg["categories"].items():
        assert set(CATS.members(["Q1", "Q3"], k)), k
    rows = C_campaign.exclusion_rows([a, b, c], mg["common"]["ids"])
    assert rows == [{"qid": "Q5", "per_run": [None, "answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: p95",
                                              None]}]


def test_common_set_ci_from_the_per_query_replicates():
    rng = np.random.default_rng(1)
    b1, b2 = 2.0 * np.exp(rng.normal(0, 0.05, 500)), 1.0 * np.exp(rng.normal(0, 0.05, 500))
    run = _run("a", {"Q1": 2.0, "Q2": 1.0, "Q3": 9.0}, ["Q1", "Q2", "Q3"], boots={"Q1": b1, "Q2": b2})
    s = C_campaign.set_score(run, ["Q1", "Q2"])
    gb = np.exp((np.log(b1) + np.log(b2)) / 2)
    assert s["n"] == 2 and abs(s["geomean"] - 2 ** 0.5) < 1e-12
    assert abs(s["lo"] - np.percentile(gb, 2.5)) < 1e-12 and abs(s["hi"] - np.percentile(gb, 97.5)) < 1e-12
    assert C_campaign.set_score(run, ["Q1", "Q3"])["lo"] is None           # Q3 has no replicates: no CI, value still given


def test_the_merged_figure_is_judged_against_every_rounds_interval():
    cis = [[1.9, 2.1], [2.0, 2.2], [1.95, 2.15]]
    assert C_campaign.p4_verdict(2.05, [2.0, 2.1, 2.05], cis) == "inside every round's CI"
    v = C_campaign.p4_verdict(2.4, [2.0, 2.1, 2.05], cis)
    assert v.startswith("difference reported: +") and "inside 0 of 3 rounds' CIs" in v
    assert C_campaign.p4_verdict(150.0, [100.0, 200.0, 160.0], None).startswith("inside the rounds' range")
    assert "outside the rounds' range" in C_campaign.p4_verdict(90.0, [100.0, 200.0, 160.0], None)
    assert C_campaign.p4_verdict(None, [1.0], cis) == "n/a"


IID = "i-%s" % "0123456789abcdef0"          # a placeholder instance id
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FX = os.path.join(ROOT, "mission-control", "src", "fixtures", "compare")


def fx(name):
    with open(os.path.join(FX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


def test_title_states_only_a_supported_difference():
    assert C_compare._pair_text({"os": 0.5, "os_lo": 0.45, "os_hi": 0.55}) == ("2.0\u00d7 faster than", "")
    t = C_compare._pair_text({"os": 1.03, "os_lo": 0.99, "os_hi": 1.07})
    assert t == ("the same within measurement spread as", " (95% CI 0.990-1.070)")      # D-215: three decimals
    assert "no interval" in C_compare._pair_text({"os": 1.1})[1]
    m = C_compare.compare([fx(n) for n in ("flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr")])
    t = m["tiers"][0]
    assert all(p["os_lo"] is not None and p["normalised_lo"] is not None for p in t["pairs"] if p["y"] == 0 and
               p["x"] == 2)
    assert t["spread_note"].startswith("Run-to-run spread is not measured for")


# ------------------------------------------------------------------ D-203
def test_account_placeholders_are_filled_from_the_stack_env(tmp_path):
    run = tmp_path / "runs" / "stk1" / "conductor" / "stk1-c-m"
    run.mkdir(parents=True)
    env = {"account": ACCT, "region": "eu-west-1", "os": {"external": True},
           "clients": [{"instance_id": IID}],
           "role_arn": "arn:aws:iam::%s:role/obench-stk1-host" % ACCT}
    (tmp_path / "runs" / "stk1" / "env.json").write_text(json.dumps(env))
    known = campaign_report.account_fills([str(run)])
    txt = json.dumps({"a": "arn:aws:ec2:eu-west-1:<account>:instance/" + IID,
                      "b": "arn:aws:iam::<account>:role/obench-stk1-host"})
    out = campaign_report.fill_accounts(txt, known)
    assert "<account>" not in out and out.count(ACCT) == 2
    page = "<code>arn:aws:iam::&lt;account&gt;:role/obench-stk1-host</code>"
    assert ACCT in campaign_report.fill_accounts(page, known, html=True)
    assert campaign_report.account_fills([str(tmp_path / "none")]) == {}


# ------------------------------------------------------------------------------------------------ with D-179
def test_merge_failures_and_the_floor_render_together_in_both_views(tmp_path, monkeypatch):
    """The synthetic campaign of test_report_concise with round 1's OS-OPT merges failed (D-179) and a TC-CAL-02 unit
    per round and system: the full report and the concise view each carry the merge section and the floor, the floor's
    OS-OPT figures of round 1 carry the merge marker (kind 3 reads the merged index), and the JSON has both."""
    import re

    _with_merges(monkeypatch)
    prev = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        prev(run, name, res, status, typ)
        m = re.match(r"^r(\d+)-TC-SER-02-(os|ch)$", name)
        if m:
            k = {"frontend": {"p50": 1.5, "p90": 1.8, "p99": 2.5, "n": 10, "errors": 0},
                 "engine": {"p50": 9.5 if m.group(2) == "os" else 1.5, "p90": 11.0, "p99": 14.0, "n": 10, "errors": 0},
                 "pull_same": {"p50": 20.0, "p90": 22.0, "p99": 25.0, "n": 10, "errors": 0},
                 "pull_unique": {"p50": 21.0, "p90": 23.0, "p99": 26.0, "n": 10, "errors": 0}}
            prev(run, "r%s-TC-CAL-02-%s" % m.groups(), {
                "kinds": k, "checks": {"pull_same": {"checked": 10, "failed": 0}, "pull_unique": {"checked": 10,
                                                                                                  "failed": 0}},
                "differences": {"engine_minus_frontend_p50_ms": k["engine"]["p50"] - 1.5,
                                "pull_unique_minus_engine_p50_ms": 21.0 - k["engine"]["p50"],
                                "pull_same_minus_engine_p50_ms": 20.0 - k["engine"]["p50"]}, "unscored": True},
                status, "floor")
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    assert list(doc["tests"]["merge_failures"]) == ["1"]
    assert doc["tests"]["per_test"]["TC-CAL-02"]["os"]["differences"]["engine_minus_frontend_p50_ms"] == 8.0
    i = full.index('id="test-TC-CAL-02"')
    j = full.find('id="test-', i + 10)
    blk = full[i:j]
    assert "2 - 1: entering the query engine" in blk and "+8.00 ms" in blk and "10 of 10 answers passed" in blk
    assert "[merges failed" in blk and 'id="merge-failures"' in full
    assert 'id="merge-failures"' in page and "unscored; p50 cost of entering the query engine" in page


PER = {"obench-logs-r1": [21, 22, 28, 22, 24, 21], "obench-spans-r1": [21, 15, 22, 20, 16, 20]}
FAILED = {"obench-logs-r1": (3, 10811, 138), "obench-spans-r1": (2, 10602, 114)}


class _Stats:
    def __init__(self, failed=None, per=None):
        self.failed, self.per, self.paths = failed or {}, per if per is not None else PER, []

    def json(self, method, path, body=None, **k):
        self.paths.append(path)
        idx = path.split("/")[1]
        n, tot, seg = self.failed.get(idx, (0, 10, 6))
        shards = {str(i): [{"routing": {"primary": True}, "segments": {"count": c}},
                           {"routing": {"primary": False}, "segments": {"count": c + 1}}]
                  for i, c in enumerate(self.per.get(idx) or [])}
        doc = {"_shards": {"total": 12, "successful": 12, "failed": 0},
               "indices": {idx: {"primaries": {"merges": {"total": tot, "total_time_in_millis": 5,
                                                          "unreferenced_file_cleanups_performed": n},
                                               "segments": {"count": seg}}, **({"shards": shards} if shards else {})}}}
        return 200, doc


def check_doc():
    return merge_check({}, sorted(FAILED), http=_Stats(FAILED))


def _man(ad, wall_s):
    m = json.loads((ad / "manifest.json").read_text()) if (ad / "manifest.json").exists() else {}
    m["wall_start_ns"] = int(wall_s * 1e9)
    write_json(str(ad / "manifest.json"), m)


def _with_merges(monkeypatch, failed=True, all_done=True):
    """The synthetic campaign of test_report_concise, every unit done (all_done) or as it is built; each OS-OPT load
    has its merge readings, round 1's with failed merges when `failed`."""
    orig = make_unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, "done" if all_done else status, typ)
        if failed and name.startswith("r1-") and name.endswith("-os"):     # start times: load, first query, others
            _man(run / name / "a1", {"TC-ING-01": 1000.0, "TC-SER-01": 10000.0}.get(name[3:-3], 20000.0))
        if name.endswith("-TC-ING-01-os"):
            ad = run / name / "a1"
            if failed and name.startswith("r1-"):
                write_json(str(ad / "merge-check.json"), check_doc())
                ingest.final_merges({}, "os", str(ad), ["logs", "spans"], check=lambda env, ix: check_doc())
                write_json(str(ad / "settle.json"), {"targets": {
                    "logs": {"settled": True, "time_to_settled_s": 2213.968},
                    "spans": {"settled": True, "time_to_settled_s": 1797.101}}})
                r = json.loads((ad / "result.json").read_text())
                r["identity"] = {"logs": True, "spans": True}
                r["targets"] = {"logs": {"last_ack_wall": 7000.0}, "spans": {"last_ack_wall": 7400.0}}
                (ad / "result.json").write_text(json.dumps(r))
            else:
                write_json(str(ad / "merge-check.json"), merge_check({}, sorted(FAILED), http=_Stats()))
                ingest.final_merges({}, "os", str(ad), ["logs", "spans"],
                                    check=lambda env, ix: merge_check({}, ix, http=_Stats()))
    monkeypatch.setattr(sys.modules[__name__], "make_unit", unit)


OPEN_LOOP = ("sweep", "hold", "peak", "dashboard")


def _mark_per_request(root):
    """Give every open-loop unit result under root the D-94 field, as runs after the change write it."""
    n = 0
    for m in root.rglob("a*/manifest.json"):
        if json.loads(m.read_text()).get("type") not in OPEN_LOOP:
            continue
        r = m.parent / "result.json"
        if r.exists():
            d = json.loads(r.read_text())
            d["window_shift"] = "per-request"
            r.write_text(json.dumps(d))
            n += 1
    return n


def _build_window_shift_note(tmp_path, name, mark):
    mains, posts = campaign(tmp_path / name)
    for m in mains:
        (m / "report" / "report.json").write_text(json.dumps({"suites": {"Q": {"geomean": 2.0}},
                                                               "overall": {"geomean": 2.0}, "per_query": {}}))
    if mark:
        assert _mark_per_request(tmp_path / name) > 0
    out = tmp_path / name / "out"
    build_campaign([str(m) for m in mains], str(out), name="t", post_paths=[str(p) for p in posts],
                   repeat_cache={"pct": 75, "source": "this campaign"})
    return (out / "index.html").read_text(), json.loads((out / "campaign-report.json").read_text())


def test_campaign_without_window_shift_renders_the_note(tmp_path):
    page, doc = _build_window_shift_note(tmp_path, "old", mark=False)
    w = doc["readings"]["window_shift"]
    assert w["without"] == w["open_loop_units"] > 0 and "TC-CON-04" in w["tests_without"]
    assert w["repeat_cache_pct"] == 75 and w["repeat_cache_source"] == "this campaign"
    assert page.count('id="window-shift"') == 1 and "Repeated filters in the open-loop tests." in page
    assert page.count("Repeated filters in the open-loop tests.") >= 2         # knees section and TC-CON-04 knees
    h4 = '<h4 class="tst" id="test-TC-CON-04">'
    if h4 in page:                                                              # and the TC-CON-04 test entry
        k = page.index("</h4>", page.index(h4)) + len("</h4>")
        assert page[k:].startswith('<p class="callout" role="note"><b>Repeated filters in the open-loop tests.</b>')
    assert 'data-j="readings|window_shift|repeat_cache_pct">75</span>%' in page
    assert 'href="#window-shift"' in page and "<!--wshift-->" not in page
    # the note sits in the throughput section, before its knee table
    i = page.index('<h2 id="throughput">')
    assert i < page.index("Repeated filters in the open-loop tests.", i) < page.index("<table", i)


def test_notes_script_adds_the_note_to_a_published_page(run, tmp_path):
    _unit(run, "r1-TC-CON-04-os", typ="sweep", result={"mix": "M-Q", "steps": []})
    rep = tmp_path / "pub"
    rep.mkdir()
    page = ('<html><body><h2 id="throughput">Throughput</h2><p>9.99</p><h4 class="tst" id="test-TC-CON-04">TC-CON-04'
            '</h4><p>knee</p></body></html>')
    (rep / "index.html").write_text(page)
    (rep / "campaign-report.json").write_text('{"x": 1}')
    assert notes.main(["--report", str(rep), "--campaign", run, "--repeat-cache-pct", "75",
                       "--repeat-cache-source", "the full M campaign"]) == 0
    html = (rep / "index.html").read_text()
    assert html.count('id="window-shift"') == 1 and html.count("Repeated filters in the open-loop tests.") == 3
    assert html.index("TC-CON-04</h4>") < html.rindex("Repeated filters in the open-loop tests.") < html.index("knee</p>")
    assert ('in the serial runs of the full M campaign, <span data-j="readings|window_shift|repeat_cache_pct">75</span>% '
            'of repeated texts used it') in html
    assert html.index('<h2 id="throughput">') < html.rindex("Repeated filters in the open-loop tests.")
    assert "<p>9.99</p>" in html and (rep / "campaign-report.json").read_text() == '{"x": 1}'
    assert json.loads((rep / "review-notes.json").read_text())["readings"]["window_shift"]["without"] == 1


def _unit_campaign_tests(run, name, res, status="done", typ="serial", attempts=None, params=None, gates_failed=()):
    atts = attempts or [{"attempt": 1, "status": status, "gates_failed": list(gates_failed),
                         "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T01:00:00Z"}]
    cur = atts[-1]["attempt"]
    d = run / name / ("a%d" % cur)
    d.mkdir(parents=True)
    parts = name.split("-")
    (run / name / "manifest.json").write_text(json.dumps({"attempts": atts, "current": cur, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": "-".join(parts[1:-1]), "params": params or {}}))
    (d / "result.json").write_text(json.dumps(res))


def ser(p50):
    return {"queries": {"QA1": {"errors": 0, "summary": {"p50": p50, "p90": p50 * 1.2, "p99": p50 * 1.5, "n": 20,
                                                         "max": p50 * 1.6}}}}


def _main_run_campaign_tests(tmp, rid, r, p50, rows_s, knee2s):
    run = tmp / "runs" / rid
    run.mkdir(parents=True)
    (run / "versions.lock.json").write_text(json.dumps({"plan": {"name": "p1-nr1-single-M"}}))
    (run / "env.redacted.json").write_text(json.dumps({"prices": {"os": 5.0, "ch": 2.5, "client": 1.0},
                                                       "clients": [{}, {}]}))
    (run / "report").mkdir()
    (run / "report" / "index.html").write_text("<p>round report %s</p>" % rid)
    for s in ("os", "ch"):
        _unit_campaign_tests(run, "r%d-TC-SER-01-%s" % (r, s), ser(p50 * (2 if s == "os" else 1)), params={"max_iter": 20})
        _unit_campaign_tests(run, "r%d-TC-ING-01-%s" % (r, s), {"rows": 1000, "seconds": 10.0, "rows_per_s": rows_s,
                                                 "identity": {"t": True}, "targets": {"t": {"rows": 1000}}},
             typ="ingest")
        _unit_campaign_tests(run, "r%d-TC-STO-01-%s" % (r, s), {"targets": {"t": {"bytes": 120000000000, "bytes_per_row": 120.0,
                                                                   "ratio_vs_parquet": 2.0}}}, typ="storage")
        _unit_campaign_tests(run, "r%d-TC-CON-04-%s" % (r, s), {"slo_p99_ms": 2000, "reading": {"max_rate_at_slo": knee2s}},
             typ="sweep")
    _unit_campaign_tests(run, "r%d-TC-ENV-03-ch" % r, {"qualified": True, "evidence": {"nodes": {"ch-1": {
        "host": "ip-10-0-0-1.x.compute.internal", "sent_gbps": 14.9, "received_gbps": 14.8, "retransmits": 0}}}},
        typ="qualify")
    _unit_campaign_tests(run, "r%d-TC-VAL-01-both" % r, {"counts": {"match": 25}, "scored": ["QA1"]}, typ="validate", attempts=[
        {"attempt": 1, "status": "done", "superseded": {"reason": "D-81: re-scored"}},
        {"attempt": 2, "status": "done", "derived_from": 1}])
    return run


def campaign(tmp):
    mains = [_main_run_campaign_tests(tmp, "rx-a1", 1, 10.0, 100.0, 1.0), _main_run_campaign_tests(tmp, "ry-a1", 2, 40.0, 400.0, 2.0)]
    posts = []
    for m, r, knee in ((mains[0], 1, 12.0), (mains[1], 2, 14.0)):
        tp = m.parent / (m.name + "-tp2")
        _unit_campaign_tests(tp, "r%d-TC-CON-04-os" % r, {"knee_target": {"knee_p99_ms": 5000}, "reading": {"max_rate_at_slo": knee}},
             typ="sweep")
        posts.append(tp)
    old = mains[0].parent / "rx-a1-tp"                    # the D-79 post-plan, replaced: found beside the main run
    _unit_campaign_tests(old, "r1-TC-CON-04-os", {"slo_p99_ms": 2000, "reading": {"max_rate_at_slo": 0.5}}, status="invalid",
         typ="sweep", gates_failed=["G-06"])
    (old / "SUPERSEDED.json").write_text(json.dumps({"label": "superseded (D-80)", "reason": "post-plan replaced"}))
    return mains, posts


# ------------------------------------------------------------------------------------------- fixture runs
def _unit(run, name, result=None, validation=None, requests=None, gates=None, params=None, typ=None):
    d = os.path.join(run, name)
    ad = os.path.join(d, "a1")
    os.makedirs(ad, exist_ok=True)
    parts = name.split("-")
    json.dump({"current": 1, "attempts": [{"attempt": 1, "status": "done", "test": "-".join(parts[1:-1]),
                                           "system": parts[-1], "round": int(parts[0][1:])}]},
              open(os.path.join(d, "manifest.json"), "w"))
    json.dump({"type": typ, "params": params or {}, "test": "-".join(parts[1:-1]), "system": parts[-1]},
              open(os.path.join(ad, "manifest.json"), "w"))
    if result is not None:
        json.dump(result, open(os.path.join(ad, "result.json"), "w"))
    if validation is not None:
        json.dump(validation, open(os.path.join(ad, "validation.json"), "w"))
    if gates is not None:
        json.dump(gates, open(os.path.join(ad, "gates.json"), "w"))
    if requests is not None:
        pq.write_table(pa.Table.from_pylist(requests), os.path.join(ad, "requests.parquet"))
    return ad


def _entry(q, lk, os_ms, ch_ms, t0="2026-01-07 23:45:00", t1="2026-01-08 00:00:00"):
    return {"qid": q, "literal_key": lk, "literals": {"t0": t0, "t1": t1},
            "os": {"status": "ok", "latency_ms": os_ms}, "ch": {"status": "ok", "latency_ms": ch_ms}}


@pytest.fixture()
def run(tmp_path):
    r = str(tmp_path / "x-t0-r1")
    os.makedirs(os.path.join(r, "report"))
    json.dump({"per_query": {"S1": {"ratio": 4.0}, "QA1": {"ratio": 9.0}, "A9": {"ratio": 2.0}}},
              open(os.path.join(r, "report", "report.json"), "w"))
    _unit(r, "r1-TC-VAL-01-both", validation={
        "summary": {"S1": {"scored": True}, "QA1": {"scored": True}, "A9": {"scored": True}},
        "entries": [_entry("S1", "a", 50, 10), _entry("S1", "a", 40, 1), _entry("QA1", "q1", 100, 10),
                    _entry("A9", "z", 30, 10)]})
    _unit(r, "r1-TC-VAL-02-both", validation={"entries": [
        _entry("S1", "b", 60, 10), _entry("QA1", "q1", 100, 10), _entry("QA1", "q2", 120, 10, "2026-01-07 23:30:00", "2026-01-07 23:45:00")]})
    with open(os.path.join(r, "r1-TC-VAL-02-both", "a1", "answers-ch.jsonl"), "w") as f:
        f.write(json.dumps({"qid": "QA1", "literal_key": "q1", "rows": [[700]]}) + "\n")
        f.write(json.dumps({"qid": "QA1", "literal_key": "q2", "rows": [[300]]}) + "\n")
    for s in ("os", "ch"):
        _unit(r, "r1-TC-SER-01-%s" % s, result={"queries": {"QA1": {"hot": [80.0, 90.0] if s == "os" else [10.0]}}},
              requests=[{"qid": "A9", "purpose": "hot", "status": "ok", "n_rows": 0}] * 4
              + [{"qid": "S1", "purpose": "hot", "status": "ok", "n_rows": 3}] * 4)
        _unit(r, "r1-TC-ING-01-%s" % s, params={"targets": {"os": ["qlogs"], "ch": ["logs"]},
                                                 "scored_targets": ["qlogs", "logs"]},
              result={"targets": {("qlogs" if s == "os" else "logs"): {"rows": 10000}}})
    return r


Q9_DIFF = {"columns": ["span_count", "trace_id"],
           "differing": [{"at": "row 1", "os": [85, "aa"], "ch": [169, "bb"], "columns": ["span_count"]}]}


# the Q25 text a run before D-292 sent (match_phrase inside eval): its HTTP 400 explanation is shown
Q25_BEFORE = ("source = obench-logs-r1 | where `@timestamp` >= '2026-01-01 00:00:00' | eval is_error = "
              "IF(match_phrase(body, '\"level\":\"ERROR\"'), 1, 0) | stats count() as total")


def _val_unit(run, rnd):
    """A TC-VAL-01 unit with one mismatch (Q9), one approx (Q19), one error (Q25) and one match (Q1)."""
    name = "r%d-TC-VAL-01-both" % rnd
    d = run / name / "a1"
    d.mkdir(parents=True)
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [{
        "attempt": 1, "status": "done", "gates_failed": [], "started": "2026-01-01T00:00:00Z",
        "ended": "2026-01-01T00:10:00Z"}], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": "validation", "test": "TC-VAL-01", "params": {}}))
    side = {"status": "ok", "n_rows": 1, "error": None, "http_status": 200, "latency_ms": 5.0}

    def e(q, o, details=None, check=None, ch_err=False, os_text="source=x"):
        return {"qid": q, "literal_set": 0, "literal_key": "k-" + q, "literals": {"t0": "2026-01-01 00:00:00"},
                "rule": "exact", "outcome": o, "reason": "row 0 differs" if o == "mismatch" else "",
                "details": details or {}, "g13": {"status": "pass"}, "texts": {"os": os_text, "ch": "SELECT 1"},
                "os": dict(side, status="error", error="MATCH_PHRASE is not supported") if ch_err else side,
                "ch": side, "check": check or {}}
    ents = [e("Q9", "mismatch", check=Q9_DIFF),
            e("Q19", "approx", {"groups": 7, "worst_rel_err": {"os": 0.03, "ch": 0.01}}),
            e("Q25", "error", ch_err=True, os_text=Q25_BEFORE), e("Q1", "match")]
    summ = {q: {"outcome": o, "scored": o in ("match", "approx")} for q, o in
            (("Q9", "mismatch"), ("Q19", "approx"), ("Q25", "error"), ("Q1", "match"))}
    (d / "validation.json").write_text(json.dumps({"ch_system": "ch", "entries": ents, "summary": summ}))
    (d / "result.json").write_text(json.dumps({"counts": {}, "status": "ok"}))


def test_explanations_render_in_the_full_report_and_the_concise_view(tmp_path, monkeypatch):
    orig = main_run

    def with_val(tmp, rid, rnd, k):
        r = orig(tmp, rid, rnd, k)
        _val_unit(r[0], rnd)
        return r
    monkeypatch.setattr(sys.modules[__name__], "main_run", with_val)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / C.FILE).read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    notes = doc["validation_notes"]
    assert set(notes) == {"Q9", "Q19", "Q25"} and [n["outcome"] for n in notes["Q9"]] == ["mismatch"]
    for html in (full, page):
        assert "plugins.query.buckets" in html and "85 spans on OS-OPT" in html     # Q9, with the run's numbers
        assert "t-digest" in html and "3.00%" in html                               # Q19 approx
        assert "MATCH_PHRASE is not supported as a scalar function" in html          # Q25 error
    # the concise view: under the query in the latency table and in its Appendix 2 entry; nothing for Q1 (match)
    lat = re.search(r'<tr id="lat-Q9".*?</tr>', page, re.S).group(0)
    assert 'class="xpl"' in lat and "plugins.query.buckets" in lat
    ent = re.search(r'<section class="xe cq" id="q-Q19".*?</section>', page, re.S).group(0)
    assert 'class="xpl"' in ent and "t-digest" in ent
    assert 'class="xpl"' not in re.search(r'<tr id="lat-Q1".*?</tr>', page, re.S).group(0)
    assert 'class="xpl"' not in re.search(r'<section class="xe cq" id="q-Q1".*?</section>', page, re.S).group(0)
    # the full report: next to the verdict in the answer validation table, not for Q1
    tbl = full[full.index("<h3>Answer validation per query"):]
    tbl = tbl[:tbl.index("</table>")]
    q9 = re.search(r'<tr><td>(?:(?!</tr>).)*?Q9(?:(?!</tr>).)*</tr>', tbl, re.S).group(0)
    assert 'class="xpl"' in q9
    q1 = re.search(r'<tr><td>(?:(?!</tr>).)*?>Q1<(?:(?!</tr>).)*</tr>', tbl, re.S).group(0)
    assert 'class="xpl"' not in q1


# ------------------------------------------------------------------ D-212
ARCH = "s3://bucket/runs/stk1/aborted-1/stk1-c-m/"
STATE = {"attempt": 2, "conductor_run": "stk1-c-m-a2", "run_started": "2026-01-02T02:32:35Z", "phase": "done",
         "ended": "2026-01-02T07:53:30Z",
         "aborted": [{"n": 1, "conductor_run": "stk1-c-m", "archive": ARCH, "signal": "restart-c-m@t1",
                      "requested": "2026-01-02T02:13:30Z", "from_phase": "halted",
                      "conductor": {"first_start": "2026-01-01T21:19:33Z", "state": "blocked_answers",
                                    "halted": {"at": "2026-01-01T23:49:30Z",
                                               "reason": "row identity (G-03) failed after the load"}}}]}


ERR_D207_REPORT_ACCURACY = ("RuntimeError: concurrent load: a client loader failed: os loader, 101 files: 30 failed, 71 not sent after a "
       "failure; logs part-1.parquet bulk 902 on the client: status 200: AmbiguousBulkError: obench-logs-r1: 1135 "
       "items of bulk 902 answered 500 translog_upload_failed_exception; they may or may not have been stored; logs "
       "part-2.parquet bulk 905 on the client: 1181 items of bulk 905 answered 500 translog_upload_failed_exception; "
       "1187 items of bulk 901 answered 500 i_o_exception")


FILES = {
    "ABORTED.json": {"conductor": {"failed_units": ["r1-TC-ING-01-os"]}},
    "events.jsonl": [{"kind": "unit_end", "unit": "r1-TC-ING-01-os", "status": "failed", "ts": "2026-01-01T23:25:23Z"},
                     {"kind": "halt", "reason": "row identity (G-03) failed after the load",
                      "ts": "2026-01-01T23:49:30Z"}],
    "r1-TC-ING-01-os/manifest.json": {"current": 1, "attempts": [{"attempt": 1, "error": ERR_D207_REPORT_ACCURACY, "status": "failed"}]},
    "r1-TC-ING-01-os/a1/load-errors.json": {"mc_line": "load errors: logs: 2,316 x 500 translog_upload_failed_exception"},
    "r1-TC-ING-01-os/a1/gates.json": [{"gate": "G-01", "status": "pass"},
                                      {"gate": "G-03", "status": "fail", "detail": "load-check.json missing"}],
}


def test_the_earlier_attempts_cause_from_its_own_records(tmp_path, monkeypatch):
    assert campreport.archives_of(STATE) == {"1": ARCH}

    def fake(args, profile=None, timeout=0):
        if args[1] == "ls":          # D-216: no load records in this archive
            raise RuntimeError("no such prefix")
        src, dst = args[2], args[3]
        rel = src[len(ARCH):]
        if rel not in FILES:
            raise RuntimeError("no such key")
        v = FILES[rel]
        with open(dst, "w") as f:
            f.write("\n".join(json.dumps(x) for x in v) if rel.endswith(".jsonl") else json.dumps(v))
        return ""
    monkeypatch.setattr(campreport, "_aws", fake)
    c = campreport.attempt_cause(campreport.attempt_records(ARCH, str(tmp_path / "a1")))
    assert c["units"][0]["at"] == "2026-01-01T23:25:23Z" and c["units"][0]["gates_failed"] == [
        {"gate": "G-03", "detail": "load-check.json missing"}]
    assert c["text"] == (
        "r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z: concurrent load: a client loader failed: os loader, 101 "
        "files: 30 failed, 71 not sent after a failure; OpenSearch answered HTTP 500 translog_upload_failed_exception "
        "(the error names bulks 902, 905), HTTP 500 i_o_exception (the error names bulk 901); load errors: logs: 2,316 "
        "x 500 translog_upload_failed_exception; then G-03 failed (load-check.json missing); the "
        "conductor halted at 2026-01-01T23:49:30Z: row identity (G-03) failed after the load")
    att = campreport.attempts_of(STATE)
    att[0]["cause"] = c
    t = campaign_report.attempt_text({"attempts": att})
    assert t.startswith("attempt 2 of 2; attempt 1 (2026-01-01T21:19:33Z to 2026-01-01T23:49:30Z, the conductor's "
                        "halt record): r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z")      # D-246
    assert t.endswith("ended by restart by restart-c-m@t1 at 2026-01-02T02:13:30Z; attempt 2 started "
                      "2026-01-02T02:32:35Z (the engine's record)")      # D-217
    m = C_compare.attempts({"runs": [{"run_id": "x", "rounds": [1], "attempts": att}]})
    assert m[0]["earlier"][0]["cause"] == c["text"] and m[0]["start"] == "2026-01-02T02:32:35Z"


def test_cli_writes_a_self_contained_page_and_the_json(tmp_path):
    from obench import cli
    paths = [os.path.join(CF.DIR, n + ".json") for n in CF.NAMES[:2]]
    assert cli.main(["report", "--compare", *paths, "--out", str(tmp_path)]) == 0
    html = (tmp_path / "compare.html").read_text()
    assert "<link" not in html and not re.search(r'(src|href)="https?:', html)     # D-197: the view's own script inline
    j = json.loads((tmp_path / "compare.json").read_text())
    assert j["campaigns"] == CF.NAMES[:2]
    m = re.search(r'<script type="application/json" id="cmpd-model">(.*?)</script>', html, re.S)
    assert json.loads(m.group(1)) == j


def test_mission_control_keeps_the_ch_version_and_the_domain_arn_on_the_concise_page_and_in_the_compare(
        tmp_path, monkeypatch):
    """What the hub serves of an external-domain campaign, through the publisher's own steps (publish_concise for the
    concise page; redact_report and the denylist for campaign-report.json, as publish_merged_reports does): the
    concise page keeps "ClickHouse 26.10.5.57" and the full domain ARN, account included; the published JSON keeps
    them in the identity block, so the Compare view (and compare.py) shows both."""
    from pathlib import Path
    from obench.mc import publish as P
    acct, ep = "123456789012", "https://search-bench-dom-abcdefghijklmnopqrstuvwxyz.eu-west-1.es.amazonaws.com"
    arn = "arn:aws:es:eu-west-1:%s:domain/bench-dom" % acct
    orig = main_run

    def external_run(tmp, rid, rnd, k):
        out = orig(tmp, rid, rnd, k)
        run = out[0]
        env = json.loads((run / "env.redacted.json").read_text())
        env.update(region="eu-west-1", az_id="euw1-az3", os={"external": True, "endpoint": ep, "label": "OS ext",
                                                              "instance_type": "or2.4xlarge.search", "count": 3},
                   ch={"version": "26.10.5.57"})
        (run / "env.redacted.json").write_text(json.dumps(env))
        (run / "compat").mkdir(exist_ok=True)
        (run / "compat" / "g01-baseline.json").write_text(json.dumps(
            {"os_version_number": "3.9.0", "ch_versions": ["26.10.5.57"], "ch_git_hashes": ["25ea79f784e1" + "0" * 28]}))
        d = run / ("r%d-COMPAT-os" % rnd) / "a1"
        d.mkdir(parents=True, exist_ok=True)
        (d / "health-before.json").write_text(json.dumps({"cluster_name": acct + ":bench-dom"}))
        return out
    monkeypatch.setattr(sys.modules[__name__], "main_run", external_run)
    out = _build(tmp_path)
    pub = P.Publisher.__new__(P.Publisher)
    pub.out, pub._hash, pub.bucket, pub.key = tmp_path / "pub", {}, None, None
    href = pub.publish_concise({"campaign": "c1"}, {"dir": "c1", "path": Path(out)})
    assert href == "reports/c1/merged-c1--concise.html"
    page = (tmp_path / "pub" / "reports" / "merged-c1--concise.html").read_text()
    assert "ClickHouse 26.10.5.57" in page and arn in page and ep in page
    js = pub.redact_report((out / "campaign-report.json").read_text())
    assert not [h for h in P.denied(js) if h != "64-hex id"]            # published, not refused
    doc = json.loads(js)
    m = C_compare.compare([doc], ["c1"])
    ident = m["tiers"][0]["runs"][0]["identity"]
    assert {i["arn"] for i in ident} == {arn} and all(i["ch_versions"] == ["26.10.5.57"] for i in ident)
    html = C_compare.render(m)
    assert arn in html and "26.10.5.57" in html


OFF = {"at": "2026-11-25T19:00:00Z", "before_step": "r1-TC-SER-01", "os_policy": "off",
       "ch_query_settings": {"use_query_condition_cache": 0},
       "os": {"obench-logs-d1-2026.01.01": {
           "kind": "daily logs, day index",
           "index.queries.cache.enabled": {"value": "false", "source": "set on the index"},
           "index.requests.cache.enable": {"value": "false", "source": "set on the index"},
           "parquet": {"index.parquet.compression_type": {"value": "ZSTD", "source": "set on the index"},
                       "index.parquet.compression_level": {"value": "3", "source": "set on the index"},
                       "index.parquet.compression.field": {"value": ["body"] * 100, "source": "set on the index"}}}},
       "ch": {"settings": {"use_query_condition_cache": {"value": "1", "changed": False}}}}


def test_run_record_reads_conversion_and_counters(tmp_path):
    run = tmp_path / "run"
    (run / "r1-TC-SER-01-os" / "a1").mkdir(parents=True)
    (run / "r1-TC-SER-01-cs" / "a1").mkdir(parents=True)
    (run / "caches.json").write_text(json.dumps(OFF))
    (run / "caches-convert.json").write_text(json.dumps({"conversions": [
        {"index": "obench-logs-r1", "status": "converted", "total_s": 12.5,
         "steps": [{"step": "close", "http": 200, "s": 1.2}, {"step": "open", "http": 200, "s": 3.4}]}]}))
    (run / "r1-TC-SER-01-os" / "a1" / "result.json").write_text(json.dumps({"cache_stats": {
        "before": {}, "after": {"query_cache": {"memory_size_in_bytes": 0}},
        "delta": {"query_cache": {"hit_count": 0, "miss_count": 0, "memory_size_in_bytes": 0},
                  "request_cache": {"hit_count": 0, "miss_count": 0, "memory_size_in_bytes": 0}}}}))
    (run / "r1-TC-SER-01-cs" / "a1" / "result.json").write_text(json.dumps({"cache_stats": {
        "before": {}, "after": {}, "delta": {"QueryConditionCacheHits": 0, "QueryConditionCacheMisses": 0}}}))
    rec = rcaches.run_record(str(run))
    h = rcaches.html({"r": rec})
    assert "obench-logs-r1" in h and "converted" in h and "12.5 s" in h and "close HTTP 200 1.2 s" in h
    assert "query cache: hits 0, misses 0" in h and "QueryConditionCacheHits 0" in h
    assert "CachedReadBufferReadFromCacheBytes 0" in h and "CachedReadBufferReadFromSourceBytes 0" in h
    assert rcaches.run_record(str(tmp_path / "none")) is None


NOANS = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


def _ls(worker_a, worker_b, groups, acked_a=None, acked_b=None):
    le = {"targets": {"obench-logs-r1": {"groups": groups, "requests": [
        {"started_utc": "2026-01-01T00:10:02.108Z"}, {"started_utc": "2026-01-01T00:10:04.648Z"}]}}}
    return campreport.load_summary({"cli-a": {"worker": worker_a, "acked": acked_a},
                                    "cli-b": {"worker": worker_b, "acked": acked_b}}, le)


WA = {"files": 4, "t1": 1767226209.6, "per_file": [
    {"target": "logs", "file": "p1", "bulk": 154, "docs": 7231, "status": 0, "reason": NOANS,
     "error": "AmbiguousBulkError: obench-logs-r1: bulk of 7231 documents answered 0; its outcome cannot be checked "
              "without a row id (unresolved)"},
    {"target": "logs", "file": "p2", "bulk": 150, "docs": 7200, "status": 0, "reason": NOANS,
     "error": "AmbiguousBulkError: obench-logs-r1: bulk of 7200 documents answered 0; (unresolved)"},
    {"target": "logs", "file": "p3", "bulk": 12, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another file of this client could not be resolved exactly"},
    {"target": "logs", "file": "p4", "bulk": 0, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another file of this client could not be resolved exactly"}]}


WB = {"files": 2, "t1": 1767226209.9, "per_file": [
    {"target": "spans", "file": "s1", "bulk": 154, "aborted": True,
     "error": "AmbiguousBulkError: load aborted: another client of this load could not be resolved exactly (client "
              "cli-a: p1)"},
    {"target": "spans", "file": "s2", "bulk": 0, "aborted": True, "error": "AmbiguousBulkError: load aborted: another "
     "client of this load could not be resolved exactly (client cli-a: p1)"}]}


NOANS_GROUP = [{"kind": "bulk", "status": "no response", "type": "RemoteDisconnected", "count": 2, "unresolved": 2,
                "first": "2026-01-01T00:10:02.108Z", "last": "2026-01-01T00:10:04.648Z"}]


def test_the_load_text_names_bulks_without_an_answer_and_a_whole_bulk_502():
    d278 = dict(WA, per_file=[dict(x, error="AmbiguousBulkError: obench-logs-r1: bulk of 7231 documents answered no "
                                   "response (connection closed); its outcome cannot be checked without a row id "
                                   "(unresolved after 3 re-sends)", reason="")
                              if x.get("status") == 0 else x for x in WA["per_file"]])
    t = campreport.load_text("u", None, _ls(d278, WB, NOANS_GROUP))
    assert "cli-a (logs) got no response (connection closed) in 2 of its 4" in t
    f502 = dict(WA, per_file=[dict(x, status=502, reason="<html>502 Bad Gateway</html>") if x.get("status") == 0 else x
                              for x in WA["per_file"]])
    g502 = [{"kind": "bulk", "status": "502", "type": "-", "count": 2, "unresolved": 2,
             "first": "2026-01-01T00:10:02.108Z", "last": "2026-01-01T00:10:03.000Z"}]
    t = campreport.load_text("u", None, _ls(f502, WB, g502))
    assert "bulk requests of client cli-a (logs) answered HTTP 502 in 2 of its 4 logs files" in t
    assert "and 2026-01-01T00:10:03Z" in t and "items inside them" not in t


def doc(qs):
    return {"merged": {"queries": {q: {"os_ms": o, "ch_ms": c, "geomean": o / c} for q, (o, c) in qs.items()}}}


def test_rows_spread_and_verdict(tmp_path):
    orig = doc({"Q1": (100.0, 10.0), "Q2": (100.0, 10.0), "Q3": (50.0, 20.0)})
    imp = doc({"Q1": (50.0, 11.0), "Q2": (105.0, 9.0), "Q3": (60.0, 20.0)})
    aa = doc({"Q1": (102.0, 10.0), "Q2": (90.0, 10.0), "Q3": (50.0, 20.0)})
    rs = {r["q"]: r for r in stackspread.rows(orig, imp, aa)}
    assert round(rs["Q1"]["ratio"], 3) == 0.5 and round(rs["Q1"]["ch_spread"], 3) == 1.1
    assert rs["Q1"]["verdict"] == "outside the spread"
    assert round(rs["Q2"]["spread"], 3) == round(1 / 0.9, 3) and rs["Q2"]["verdict"] == "within the spread"
    assert rs["Q3"]["verdict"] == "outside the spread"          # 1.2 against a spread of 1.0
    s = stackspread.summary(list(rs.values()))
    assert s["n"] == 3 and s["outside"] == 2 and s["within"] == 1
    for concise in (False, True):
        h = stackspread.html(list(rs.values()), concise)
        assert "Stack-to-stack spread (D-325)" in h and "ClickHouse spread B/A" in h and "outside the spread" in h
    for n, d in (("o", orig), ("i", imp)):
        (tmp_path / n).mkdir()
        (tmp_path / n / "campaign-report.json").write_text(json.dumps(d))
    assert stackspread.main(["--orig", str(tmp_path / "o"), "--imp", str(tmp_path / "i"), "--out",
                             str(tmp_path / "out")]) == 0
    j = json.loads((tmp_path / "out" / "stackspread.json").read_text())
    assert j["summary"]["n"] == 3 and (tmp_path / "out" / "concise.html").exists()
    assert all(r["os_aa"] is None for r in j["rows"])           # no A/A given: ClickHouse spread only


def err(code, reason):
    return {"http_status": code, "status": "rejected" if code == 429 else "error", "n_rows": 0,
            "error": "HTTP %d: %s" % (code, json.dumps({"error": {"reason": "Error occurred in OpenSearch engine: "
                                                                            + reason, "type": "X"}}))}


OK = {"http_status": 200, "status": "ok", "error": None}


def test_answer_check_sets_with_http_status_and_reason():
    q9 = [{"qid": "Q9", "outcome": "error", "os": err(429, "[x] Failed to allocate 1 bytes (limit: 2)"), "ch": OK},
          {"qid": "Q9", "outcome": "mismatch", "reason": "row 0 differs", "os": OK, "ch": OK},
          {"qid": "Q9", "outcome": "error", "os": err(429, "[x] Failed to allocate 3 bytes (limit: 2)"), "ch": OK}]
    t = campaign_report.val_text({"sets": 3}, q9)
    assert t == ("TC-VAL-01 not passed in 3 of 3 literal sets: answers differ in 1 (row 0 differs); OpenSearch HTTP 429 "
                 "in 2 of 3 ([x] Failed to allocate 1 bytes (limit: 2))")
    r = C_compare.reason(["answer gate: " + t + campaign_report.ALSO + "failed executions in a serial latency unit (D-184): x"])
    assert C_compare.short_reasons(r) == ["answers differ in 1 of 3 sets; OpenSearch HTTP 429 in 2 of 3 (TC-VAL-01)",
                                  "failed executions"]
    q36 = [{"qid": "Q36", "outcome": "error", "os": err(400, "Field [LOG_LEVEL] not found."), "ch": OK}] * 3
    t = campaign_report.val_text({"sets": 3}, q36)
    assert t == "TC-VAL-01 error in 3 of 3 literal sets: OpenSearch HTTP 400 in 3 of 3 (Field [LOG_LEVEL] not found.)"
    assert C_compare.short_reasons(C_compare.reason(["answer gate: " + t])) == [
        "OpenSearch HTTP 400 in 3 of 3 (TC-VAL-01): Field [LOG_LEVEL] not found"]
    assert campaign_report.val_text({"sets": 3}, [{"qid": "Q1", "outcome": "mismatch", "os": OK, "ch": OK}]) is None


def test_hosts_up_while_halted(monkeypatch):
    lines = []
    B = 1795300000
    for h in ("ch-1", "cli-a"):
        for e in range(B + 1000, B + 1201, 10):
            lines.append("2026 1 runs/stk1/hostmon/%s/%s-%d.jsonl" % (h, h, e))
    monkeypatch.setattr(campreport, "_aws", lambda args, profile=None, timeout=0: "\n".join(lines))
    import datetime as dt
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = campreport.hosts_up("s3://b/runs/stk1/hostmon/", iso(B + 1000), iso(B + 1200))
    assert r["hosts"] == 2 and r["files_min"] == 21 and r["max_gap_s"] == 10
    assert campreport.hosts_up("s3://b/runs/stk1/hostmon/", iso(B + 5000), iso(B + 6000)) is None
    cost = {"1": {"usd_per_h": 1.0}}
    runs = [{"rounds": [1], "attempts": [
        {"attempt": 1, "start": iso(B), "end": iso(B + 1000), "halted_hosts": r},
        {"attempt": 2, "start": iso(B + 1200), "current": True}]}]
    campaign_report.earlier_attempt_cost(runs, cost)
    assert cost["1"]["earlier_attempts"][0]["halted_up"] == ("the stack's 2 hosts wrote host telemetry every 10 s "
                                                            "throughout (hostmon, largest gap 10 s)")
    assert "while halted the stack&#x27;s 2 hosts" in campaign_report.earlier_cost_html(cost)


def _geo(xs):
    return math.exp(sum(math.log(x) for x in xs) / len(xs))


def _run_d241_report_accuracy5(rid, ratios, scored, failed, own=None):
    return {"run_id": rid, "per_query": {q: {"ratio": v} for q, v in ratios.items()}, "scored_ids": scored,
            "excluded": {"answers": [], "empty": [], "failed": failed}, **({"sensitivity": own} if own else {})}


# ------------------------------------------------------------------ D-241
def test_the_merged_reading_leaves_out_what_the_round_left_out_for_another_gate():
    # Q9 failed in a serial unit and the answer check left it out too: the round's own reading did not add it back
    own = {"overall": {"geomean": _geo([2.0, 3.0, 4.0, 2.5]), "n": 4}, "added": ["Q38"], "not_compared": [],
           "other_gate": ["Q9"], "per_query": {"Q38": 2.5}, "values": {"Q38": ["OS round 1: 5 of 5 at the 60 s limit"]}}
    r = _run_d241_report_accuracy5("a", {"Q1": 2.0, "Q2": 3.0, "Q3": 4.0, "Q9": 9.0}, ["Q1", "Q2", "Q3"], ["Q9", "Q38"], own)
    sv = campaign_report.sensitivity([r], {"common": {"ids": ["Q1", "Q2", "Q3"]}, "overall": {"geomean": _geo([2, 3, 4])}})
    assert sv["added"] == ["Q38"] and sv["other_gate"] == ["Q9"] and sv["n"] == 4
    assert sv["geomean"] == pytest.approx(own["overall"]["geomean"])          # the round's own value, as per round
    h = campaign_report.sensitivity_html(sv)
    assert "over 4 queries" in h and "(Q38)" in h and "so not added: Q9." in h
    row = {"run": "a", "round": 1, "query": "Q38", "system": "os", "test": "TC-SER-01", "failed": 5, "total": 5,
           "kinds": {"timeout": 5}, "http": [], "reasons": ["no answer within 60 s"], "probe": "not probed"}
    doc = {"serial_failures": [row], "merged": {"sensitivity": sv}}
    assert "Not added, left out by another gate in some round as well: Q9." in concise.serial_failures_html(doc)


def archived_plan(d) -> str:
    """The quick plan with both ClickHouse schemas, as runs recorded before D-158 ran it."""
    p = os.path.join(str(d), "quick-ch-cs.yaml")
    with open(p, "w") as f:
        f.write("schema: obench-plan/1\nextends: %s\nname: quick-ch-cs\nsystems: [os, ch, cs]\n" % QUICK)
    return p


@pytest.fixture(scope="module")
def run_cs(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path_factory.mktemp("d148")
    assert cli.main(["run", "--plan", archived_plan(root), "--tier", "XS", "--round-index", "1", "--only",
                     "TC-ING-01,TC-SER-01", "--env", "fake", "--runs", str(root), "--run-id", "b"]) == 0
    return root / "b"


def _interrupted(run_cs, tmp_path):
    """The reviewer's case: exporter TC-SER-01 done, the ClickStack load done, ClickStack TC-SER-01 never started."""
    run = tmp_path / "run"
    shutil.copytree(run_cs, run)
    shutil.rmtree(run / "report", ignore_errors=True)
    shutil.rmtree(run / "report-clickstack", ignore_errors=True)
    assert (run / "r1-TC-ING-01-cs").is_dir() and (run / "r1-TC-SER-01-ch").is_dir()
    shutil.rmtree(run / "r1-TC-SER-01-cs")
    st = json.loads((run / "state.json").read_text())
    for step in st["steps"]:
        if step["test"] == "TC-SER-01":
            assert "cs" in step["systems"]
            step["status"] = "pending"
    (run / "state.json").write_text(json.dumps(st))
    return run


def test_clickstack_report_scores_no_query_from_the_exporter(run_cs, tmp_path):
    from obench.report.build import build
    run = _interrupted(run_cs, tmp_path)
    build(str(run))
    ex = json.loads((run / "report" / "report.json").read_text())
    cs = json.loads((run / "report-clickstack" / "report.json").read_text())
    assert ex["per_query"]                                             # OS-OPT / exporter is scored
    assert not cs["per_query"] and not (cs.get("overall") or {}).get("n")


# fake ids: the zero-padded shape of an instance id, never a real one
IDS = ["i-00000000000000c0%d" % k for k in (1, 2, 3)] + ["i-00000000000000c1a", "i-00000000000000c1b"]
IID_REPORT_EC2_HOSTS = re.compile(r"\bi-[0-9a-f]{8,17}\b")
ACCOUNT = "111122223333"


def _hosts_env(ids=IDS):
    return {"region": "us-west-2", "az": "us-west-2a", "az_id": "usw2-az1",
            "ch": {"count": 3, "instance_type": "r8g.4xlarge",
                   "hosts": [{"name": "ch-%d" % (k + 1), "instance_id": i, "instance_type": "r8g.4xlarge",
                              "private_ip": "10.0.0.%d" % (k + 1), "private_dns": "ip-10-0-0-%d.x.internal" % (k + 1)}
                             for k, i in enumerate(ids[:3])]},
            "clients": [{"name": "cli-%s" % c, "instance_id": i, "instance_type": "c7g.8xlarge",
                         "private_ip": "10.0.1.%d" % k} for k, (c, i) in enumerate(zip("ab", ids[3:]))],
            "client_spec": {"count": 2, "instance_type": "c7g.8xlarge", "root_gb": 400},
            "resources": {"instances": list(ids)}}


def _with_hosts(run_path, env_extra):
    p = "%s/env.redacted.json" % run_path
    env = json.load(open(p))
    env.update(env_extra)
    json.dump(env, open(p, "w"))


def _page(extra_in="", extra_out="", env=None):
    rows = envinfo.ec2_rows("r1", envinfo.ec2_hosts(env or _hosts_env()))
    t = envinfo.ec2_html(rows).replace("</table>", extra_in + "</table>")
    return "<html><body><h2>Systems</h2><p>%s</p>%s<p>after</p></body></html>" % (extra_out, t)


def _pub(tmp_path):
    b, _ = home(tmp_path)
    return P.Publisher(str(b), None, str(tmp_path / "out"))


def test_publisher_still_refuses_ids_outside_the_table_and_account_ids_anywhere(tmp_path):
    pub = _pub(tmp_path)
    # an instance id outside the table (a data sample, an answer, evidence) is denied and replaced
    txt = _page(extra_out="host.id i-00000000000000c09 in a sample")
    assert P.denied(txt, ec2=True) == [r"\bi-[0-9a-f]{8,17}\b"]
    out = pub.redact_report(txt, ec2=True)
    assert "i-00000000000000c09" not in out and set(IID_REPORT_EC2_HOSTS.findall(out)) == set(IDS) and P.denied(out, ec2=True) == []
    # a cell in the table that is not exactly an instance id or a masked instance ARN
    for bad in ("<tr><td><code>%s</code> 10.0.0.1</td></tr>" % IDS[0], "<tr><td>%s</td></tr>" % IDS[0]):
        txt = _page(extra_in=bad)
        assert P.denied(txt, ec2=True)
        out = pub.redact_report(txt, ec2=True)
        assert not IID_REPORT_EC2_HOSTS.search(out) and "10.0.0.1" not in out
    # D-191: an account id outside the table, inside it, and in an instance ARN is kept, and keeps the exception
    for txt in (_page(extra_out="account %s" % ACCOUNT), _page(extra_in="<tr><td>%s</td></tr>" % ACCOUNT),
                _page(extra_in="<tr><td><code>arn:aws:ec2:us-west-2:%s:instance/%s</code></td></tr>" % (
                    ACCOUNT, IDS[0]))):
        assert P.denied(txt, ec2=True) == []
        out = pub.redact_report(txt, ec2=True)
        assert out == txt
    # an address inside the table cancels the exception for the whole table
    out = pub.redact_report(_page(extra_in="<tr><td>10.0.0.9</td></tr>"), ec2=True)
    assert not IID_REPORT_EC2_HOSTS.search(out) and "10.0.0.9" not in out


def _build_report_ec2_hosts(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    _with_hosts(a[0], _hosts_env())
    _with_hosts(b[0], _hosts_env(["i-00000000000000d0%d" % k for k in range(1, 6)]))
    out = tmp_path / "out-built"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    return out


def test_published_full_report_is_redacted_as_before_when_the_table_is_not_clean(tmp_path):
    out = _build_report_ec2_hosts(tmp_path)
    p = out / "index.html"
    p.write_text(p.read_text().replace(envinfo.EC2_CLOSE, "<p>10.0.0.9</p>%s" % envinfo.EC2_CLOSE))
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    shutil.copytree(out, h / "www" / "reports" / "c1")
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert pub.publish_merged_reports(camp, st) == []
    body = (tmp_path / "out" / "reports" / "merged-c1.html").read_text()
    assert "10.0.0.9" not in body and not IID_REPORT_EC2_HOSTS.search(body)


def home(tmp_path):
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/r1/sweep"):
        (h / d).mkdir(parents=True)
    st = {"campaign": "c1", "created": "2026-01-01T00:00:00Z", "spec_hash": "s" * 64,
          "jobs": {"j1": {"kind": "round", "phase": "running", "run": "r1", "account": "a", "stack": "C",
                          "code_hash": "h" * 64, "conductor_run": "r1-j1",
                          "conductor": {"current": "r1-TC-SER-01", "rounds": {"1": [3, 10]}, "state": "running",
                                        "steps": 5, "steps_done": 2},
                          "guards": {"ok": True, "problems": [], "public_ip": "198.51.100.9"},
                          "history": [{"t": "2026-01-01T00:00:00Z", "from": "pending", "to": "running", "note": ""}]},
                   "j2": {"kind": "tune", "phase": "pending", "history": []}},
          "events": [{"id": 1, "t": "2026-01-01T00:00:00Z", "job": None, "kind": "x", "text": "t", "level": "info"}],
          "frozen": {"sweep": {"os": {"conc": 96}}}, "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": "2026-01-01T00:01:00Z", "spend_usd": 1.5,
              "jobs": [{"id": "j1", "phase": "running", "units": 10, "units_done": 3}],
              "stacks": [{"run": "r1", "down": None}], "alerts": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    env = {"run_id": "r1", "bucket": "b", "data_bucket": "b", "az_id": "usw2-az2", "topology": "smoke",
           "os": {"instance_type": "or2.xlarge.search", "domain": "obench-r1", "endpoint": "https://x"},
           "ch": {"instance_type": "r8g.xlarge", "tag": "v1", "hosts": ["10.0.0.1"], "secret_arn": "arn:x"},
           "client_spec": {"instance_type": "c7g.2xlarge"},
           "clients": [{"name": "cli-a", "public_ip": "198.51.100.1"}]}
    (h / "stacks" / "r1" / "env.json").write_text(json.dumps(env))
    (h / "stacks" / "r1" / "record-j1.json").write_text(json.dumps(
        {"job": "j1", "code_commit": "abc", "dataset": {"manifest_sha256": "m" * 64}, "az_id": "usw2-az2",
         "loader_setting": {"os": {"conc": 96}}}))
    (h / "stacks" / "r1" / "sweep" / "sweep-os.json").write_text(json.dumps(
        {"system": "os", "rule": {"errors": 0}, "steps": [{"step": "os-c24", "conc": 24, "rows_per_s": 10.0,
                                                          "rule_ok": True}]}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000", "profile": None}},
                                 "controller": {"account": "a"}, "stacks": {"C": {"run_id": "r1"}}}))
    return b, h
