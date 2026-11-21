# SPDX-License-Identifier: Apache-2.0
"""The concise view of the merged campaign report (obench.report.concise, D-122): concise.html beside index.html with
the test summary, latency per query, table definitions and query set; every query id opens an entry of the page; the
switch links both pages both ways; nothing identifying a host, instance, address or account reaches the page; Mission
Control publishes it beside the merged report with the links pointed at the published names."""
import json
import math
import re
import time

from obench.catalog import REPO_ROOT
from obench.mc import publish as P
from obench.report import concise as C
from test_mc_publish import home
from test_report_viz import main_run

SCRIPT = re.compile(r"<script\b([^>]*)>")
EXTERNAL = re.compile(r'(?:src|href)="(?:https?:)?//')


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


def test_concise_view_is_written_beside_the_full_report_and_links_both_ways(tmp_path):
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / C.FILE).read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    # the four parts, in order
    ids = re.findall(r'<h2 id="([a-z]+)">', page)
    assert ids == ["summary", "latency", "tables", "queries"]
    # the switch: each page marks itself current and links the other
    assert '<a aria-current="page">Concise</a><a href="index.html">Full report</a>' in page
    assert '<a href="concise.html">Concise</a><a aria-current="page">Full report</a>' in full
    # one inline script (the panel), nothing fetched
    assert SCRIPT.findall(page) == [""] and not EXTERNAL.search(page)
    # every query link opens an entry of this page, and every entry is linked from the latency table
    entries = set(re.findall(r'<section class="xe cq" id="(q-[^"]+)"', page))
    links = set(re.findall(r'<a href="#(q-[^"]+)">', page))
    assert entries and links == entries
    # every link into the full report names an entry it has
    full_entries = set(re.findall(r'<section class="xe" id="(ex-[^"]+)"', full))
    deep = set(re.findall(r'href="index\.html#([^"]+)"', page))
    assert deep and deep <= full_entries
    # the merged JSON keeps each system's median per query (geomean over the rounds), which the page shows
    q = doc["merged"]["queries"]["A1"]
    assert q["per_stack_os_ms"] == [40.0, 90.0] and q["per_stack_ch_ms"] == [20.0, 30.0]
    assert math.isclose(q["os_ms"], math.sqrt(40.0 * 90.0)) and q["readings"] == ["lower latency: ch"] * 2
    row = re.search(r'<tr id="lat-A1".*?</tr>', page, re.S).group(0)
    assert ">%s</td>" % C._ms(q["os_ms"]) in row and ">%s</td>" % C._ms(q["ch_ms"]) in row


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


def test_a_failed_concise_build_still_leaves_a_page_that_links_the_full_report(tmp_path, capsys):
    p = C.write({"runs": [1]}, str(tmp_path), "broken", REPO_ROOT, wa={"queries": {"Q1": {}}})
    body = open(p).read()
    assert 'href="index.html">full report</a>' in body and "could not be built" in body
    assert "concise view not built" in capsys.readouterr().err


def test_mission_control_publishes_the_concise_view_beside_the_merged_report(tmp_path):
    assert P.CONCISE_FILE == C.FILE
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    st["stacks"] = {"hv1c": {}}
    d = h / "www" / "reports" / "p0-s"
    d.mkdir(parents=True)
    (d / "index.html").write_text('<a href="concise.html">Concise</a><a href="round-hv1c-r1.html">r1</a>')
    (d / C.FILE).write_text('<a href="index.html">Full report</a><a href="index.html#ex-Q1">Q1</a> account 123456789012')
    (d / "round-hv1c-r1.html").write_text("<p>round</p>")
    (d / "campaign-report.json").write_text(json.dumps({"runs": [
        {"stack": "hv1c", "path": "/x/results-mirror/b/runs/hv1c/conductor/hv1c-r1"}], "notes": {}}))
    t = time.time()
    import os
    os.utime(d / "index.html", (t, t))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, st) == []
    m = camp["merged_reports"][0]
    assert m["concise"] == "reports/c1/merged-p0-s--concise.html"
    full = (tmp_path / "out" / "reports" / "merged-p0-s.html").read_text()
    page = (tmp_path / "out" / "reports" / "merged-p0-s--concise.html").read_text()
    assert 'href="merged-p0-s--concise.html"' in full and 'href="merged-p0-s--round-hv1c-r1.html"' in full
    assert 'href="merged-p0-s.html">Full report' in page and 'href="merged-p0-s.html#ex-Q1"' in page
    assert "account 123456789012" in page                     # D-191: kept


def _two_round_doc(os_q1, ch_q1):
    """_doc() with Q1's per-round medians replaced."""
    d = _doc()
    q = d["merged"]["queries"]["Q1"]
    q["per_stack_os_ms"], q["per_stack_ch_ms"] = os_q1, ch_q1
    q["os_ms"], q["ch_ms"] = math.sqrt(os_q1[0] * os_q1[1]), math.sqrt(ch_q1[0] * ch_q1[1])
    return d


def test_round_spread_lists_queries_whose_rounds_disagree():
    """D-183: with two or more rounds, each system's round spread per query, each round's median in the plot, and a
    table of the queries whose rounds differ by SPREAD_FLAG or more on either system."""
    page = C.render(_two_round_doc([20.0, 50.0], [10.0, 10.5]), "s-test", REPO_ROOT, _wa())
    row = re.search(r'<tr id="lat-Q1".*?</tr>', page, re.S).group(0)
    assert '<td class="rsp hi">2.50\u00d7</td>' in row and '<td class="rsp">1.05\u00d7</td>' in row
    assert 'title="OS-OPT round 1: 20.0 ms"' in row and 'title="OS-OPT round 2: 50.0 ms"' in row
    assert 'title="CH round 2: 10.5 ms"' in row and row.count('<i class="rg ') == 2
    box = re.search(r'<div class="rcb">.*?</div></div>', page, re.S).group(0)
    assert "<b>1 of 2</b> timed queries" in box and 'href="#lat-Q1"' in box and 'href="#lat-Q2"' not in box
    assert ">2.00\u00d7</td><td>4.76\u00d7</td>" in box          # the per-round ratios 20/10 and 50/10.5
    assert ">1.95\u00d7</b>" in box and ">2.05\u00d7</b>" in box   # the headline of each round
    assert '<th class="rsp">OS-OPT<br>round spread</th>' in page and page.count('<td colspan="8">') >= 1


def test_round_spread_says_when_every_round_agrees():
    page = C.render(_two_round_doc([20.0, 21.0], [10.0, 10.2]), "s-test", REPO_ROOT, _wa())
    box = re.search(r'<div class="rcb">.*?</div></div>', page, re.S).group(0)
    assert "rounds agree within 1.5\u00d7 on both systems" in box.replace("&times;", "\u00d7") and "<table>" not in box


def test_one_round_keeps_the_table_as_before():
    d = _doc()
    for q in d["merged"]["queries"].values():
        q["per_stack_os_ms"], q["per_stack_ch_ms"] = q["per_stack_os_ms"][:1], q["per_stack_ch_ms"][:1]
    page = C.render(d, "s-test", REPO_ROOT, _wa())
    assert 'class="rcb"' not in page and "round spread" not in page and 'class="trk rr"' not in page
    assert '<td colspan="6">' in page
