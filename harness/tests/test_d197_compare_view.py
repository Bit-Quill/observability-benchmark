# SPDX-License-Identifier: Apache-2.0
"""D-197: the comparison view's model (obench.report.compare, mirrored by mission-control/src/compare.ts), the page
`obench report --compare` writes (mission-control/src/compare-view.js inlined), and the TC-SER-01 timed executions in
campaign-report.json.

The renderer itself is plain JavaScript and is tested with the app (mission-control/src/compare-view.test.ts: well-formed
SVG, no NaN/None/undefined, the 1/2/4-campaign layouts, the panel); the real-data fixtures (fixtures/compare/real/, the
three OpenSearch flavour campaigns, S and M) are shared with it."""
import copy
import json
import os
import re

import pytest

import compare_fixtures as CF
from obench.report import compare as C


def _load(n, d=CF.DIR):
    with open(os.path.join(d, n + ".json"), encoding="utf-8") as f:
        return json.load(f)


REAL = ["%s-%s" % (c, t) for t in ("S", "M") for c in CF.REAL]


@pytest.fixture(scope="module")
def model():
    return C.compare([_load(n) for n in CF.NAMES], CF.NAMES)


@pytest.fixture(scope="module")
def real():
    return C.compare([_load(n, CF.REAL_DIR) for n in REAL], REAL)


def test_the_real_fixtures_give_the_expected_comparison_mission_control_is_tested_against(real):
    with open(os.path.join(CF.DIR, "expected-real.json"), encoding="utf-8") as f:
        assert json.loads(json.dumps(real)) == json.load(f)


def test_the_real_fixtures_hold_no_account_id_endpoint_or_stack_name():
    for n in REAL:
        with open(os.path.join(CF.REAL_DIR, n + ".json"), encoding="utf-8") as f:
            txt = f.read()
        assert set(re.findall(r"(?<![0-9.])[0-9]{12}(?![0-9])", txt)) == {"123456789012"}, n
        assert not re.search(r"\bp0[a-z]{2}[0-9]|\bi-[0-9a-f]{8,17}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b(?<!26\.10\.5\.57)", txt), n
        hosts = set(re.findall(r"https://([^\"/]+)", txt))
        assert hosts and all(h.startswith(CF.HOST[len("https://"):]) for h in hosts), n


def test_labels_colours_and_shapes_follow_the_flavour_and_the_order(model, real):
    s = model["tiers"][0]
    assert [(r["label"], r["short"]) for r in s["runs"]] == [
        ("OS 3.7 own domain", "3.7 own"), ("OS 3.9 test, no dedicated managers, build 2026-01-01", "3.9 test"),
        ("OS 3.9 test, dedicated managers, build 2026-01-02", "3.9 test mgr")]      # D-284: the fixtures' es-test
    assert [(r["colour"], r["shape"]) for r in s["runs"]] == [(0, "circle"), (1, "tri"), (2, "sq")]
    # the real fixtures keep the endpoint's environment as the placeholder `es-test` (compare_fixtures.scrub)
    assert [r["short"] for r in real["tiers"][1]["runs"]] == ["3.7 own", "3.9 test", "3.9 test mgr"]
    # the same version and managers in two regions: the region tells them apart; the same campaign twice: numbered
    a, b = _load("flv-s-os39-nomgr"), copy.deepcopy(_load("flv-s-os39-nomgr"))
    for i in b["systems"]["os_identity"].values():
        i["region"] = "us-east-1"
    m = C.compare([a, b, a], ["a", "b", "c"])["tiers"][0]
    assert [r["short"] for r in m["runs"]] == ["3.9 test eu-west-1 a", "3.9 test us-east-1", "3.9 test eu-west-1 c"]


def test_pairs_each_against_the_reference_and_the_one_before():
    assert C.view_pairs(1) == [] and C.view_pairs(2) == [[1, 0]]
    assert C.view_pairs(4) == [[1, 0], [2, 0], [2, 1], [3, 0], [3, 2]]
    docs = [_load(n) for n in CF.NAMES[:3]]
    for k in (1, 2, 4):
        t = C.compare((docs * 2)[:k], ["c%d" % i for i in range(k)])["tiers"][0]
        assert t["view_pairs"] == C.view_pairs(k)
        assert all(len(c["view"]) == len(t["view_pairs"]) for c in t["categories"])
        assert all(len(q["view"]) == len(t["view_pairs"]) and len(q["detail"]) == k for q in t["queries"])


def test_the_takeaway_is_built_from_the_numbers(model, real):
    s = model["tiers"][0]
    pp = {(p["x"], p["y"]): p["os"] for p in s["pairs"]}
    assert s["takeaway"].startswith("On tier S, OS 3.9 test, no dedicated managers, build 2026-01-01 is %.1f\u00d7 "
                                    "faster than OS 3.7 own domain (no interval: a report built before D-199); "
                                    % (1 / pp[(1, 0)]))   # D-199
    mg = "OS 3.9 test, dedicated managers, build 2026-01-02"
    assert ("timed executions failed in TC-SER-01 on %s and in TC-SER-02 on %s (HTTP 503, timeouts)" % (mg, mg)
            ) in s["takeaway"]                                                                    # D-244, D-259
    m = real["tiers"][1]["takeaway"]
    assert m.startswith("On tier M, OS 3.9 test, no dedicated managers is 2.4\u00d7 faster than OS 3.7 own domain; ")
    assert "OS 3.9 test, dedicated managers is 3% slower than OS 3.9 test, no dedicated managers" in m
    one = C.compare([_load("flv-s-os37")], ["a"])["tiers"][0]
    assert one["takeaway"] == ("OS 3.7 own domain on tier S: OpenSearch takes %.2f\u00d7 ClickStack's time over %d "
                               "queries") % (
        one["runs"][0]["common"]["geomean"], one["common"]["n"])
    assert C._rel(1.004) == "about as fast as" and C._rel(0.5) == "2.0\u00d7 faster than"
    assert C._rel(1.3) == "1.3\u00d7 slower than" and C._rel(1.1) == "10% slower than" and C._rel(None) is None


def test_the_per_campaign_context(real):
    r = real["tiers"][1]["runs"][2]           # OS 3.9 with dedicated managers, tier M
    assert r["ingest"][0]["os"]["rows"] == 2001683408 and r["ingest"][0]["os"]["targets"]["logs"]["settled_s"] > 0
    assert set(r["cal"][0]["os"]) == {"ping", "frontend", "engine", "pull_unique", "pull_same"}
    assert r["cal"][0]["os"]["engine"] > r["cal"][0]["os"]["frontend"]
    assert r["val01"] == [{"round": 1, "match": 34, "approx": 9, "error": 2, "mismatch": 0, "scored": 43,   # D-209
                           "checked": 45, "mismatch_ids": [], "error_ids": ["Q25", "Q36"]}]
    assert r["cost"][0]["usd"] == pytest.approx(79.1) and r["sensitivity"][0]["n"] == 42
    f = [x for x in r["failures"] if x["qid"] == "Q9"]
    assert f and f[0]["http"] == [503] and f[0]["test"] == "TC-SER-02" and f[0]["reason"]
    q9 = next(q for q in real["tiers"][1]["queries"] if q["id"] == "Q9")
    assert q9["detail"][2]["why"] == "SER-02 503 1/1"
    q3 = next(q for q in real["tiers"][1]["queries"] if q["id"] == "Q3")
    assert q3["detail"][2]["os_p99"] > q3["detail"][2]["os_p90"] > q3["per_run"][2]["os_ms"]
    assert q3["detail"][2]["os_n"] == 20 and len(q3["detail"][2]["os_exec"][0]) == 20   # D-197's executions
    assert r["attempts"][0]["of"] == 1 and real["tiers"][1]["runs"][1]["attempts"][0]["of"] == 2    # D-202
    assert r["cost"][0]["own_usd"] == pytest.approx(38.9045) and r["cost"][0]["external_os_usd"] > 0   # D-200


def test_tails_and_the_control(real):
    t = real["tiers"][1]
    assert t["ch_name"] == "ClickStack" and t["ch_short"] == "CS"
    assert {r["stack_hw"]["ch"] for r in t["runs"]} == {"3 x r8g.4xlarge"}
    assert {r["stack_hw"]["clients"] for r in t["runs"]} == {"2 x c7g.8xlarge"}
    for tl in t["tails"]:
        assert tl["p50"] < tl["p90"] < tl["p99"]


def test_a_report_without_the_new_fields_still_compares(model):
    m = model["tiers"][1]                     # old-m-os37: built before D-188, D-189 and D-197
    r = m["runs"][0]
    assert r["ingest"] == [] and r["cost"] == [] and r["val01"] == [] and r["sensitivity"] == [] and r["failures"] == []
    assert all(q["detail"][0]["os_p90"] is None and q["detail"][0]["os_exec"] is None for q in m["queries"])
    assert m["ch_name"] == "ClickHouse or ClickStack"
    s = model["tiers"][0]
    assert all(isinstance(x, list) for x in s["queries"][0]["detail"][0]["os_exec"])        # with executions
    assert s["queries"][0]["detail"][1]["os_exec"] is None                                    # without


def test_the_cli_page_carries_the_view_and_nothing_from_outside(tmp_path, real):
    html = C.render(real)
    js, css = C.view_files()
    assert css in html and js in html and C.BOOT in html
    assert not re.search(r'(src|href)="https?:|<link|@import|url\(', html)
    body = html[html.index('<script type="module">') + 22:html.rindex("</script>")]
    assert "</script" not in body.lower() and "<!--" not in body
    m = re.search(r'<script type="application/json" id="cmpd-model">(.*?)</script>', html, re.S)
    assert "<" not in m.group(1) and json.loads(m.group(1)) == json.loads(json.dumps(real))
    evil = copy.deepcopy(real)
    evil["tiers"][0]["takeaway"] = "</script><img src=x onerror=alert(1)>"
    page = C.render(evil)
    assert "</script><img" not in page and page.count("</script>") == 2


def test_campaign_report_keeps_the_timed_executions():
    from obench.report import campaign_tests as CT
    assert CT.exec_ms([12.3456, 7, None, float("nan")]) == [12.35, 7.0] and CT.exec_ms(None) is None
    assert CT.exec_ms([]) is None
    units = [{"round": 1, "system": s, "status": "done", "result": {"queries": {"A1": {
        "errors": 0, "hot": [10.004, 11.0, 9.5] if s == "os" else [3.0, 3.1, 2.9],
        "summary": {"p50": 10.0 if s == "os" else 3.0, "p90": 11, "p99": 11, "n": 3, "max": 11}}}}} for s in ("os", "ch")]
    data = {}
    CT.sec_serial(units, [1], data)
    assert data["TC-SER-01"]["A1"]["os"]["rounds"]["1"]["ms"] == [10.0, 11.0, 9.5]
    m = C.compare([{"tests": {"per_test": data}, "merged": {"queries": {"A1": {"geomean": 3.3, "os_ms": 10, "ch_ms": 3}},
                                                             "common": {"ids": ["A1"]}}}], ["a"])
    assert m["tiers"][0]["queries"][0]["detail"][0]["os_exec"] == [[10.0, 11.0, 9.5]]


def test_the_published_copy_keeps_every_field_the_view_reads():
    """The publisher's redaction (D-191: account ids and ARNs kept) over the real-data fixtures: the comparison of the
    published copies is the comparison of the files."""
    from obench.mc import publish as P
    pub = P.Publisher.__new__(P.Publisher)
    docs = [_load(n, CF.REAL_DIR) for n in REAL]
    pubd = [json.loads(pub.redact_report(json.dumps(d))) for d in docs]
    assert json.dumps(C.compare(pubd, REAL), sort_keys=True) == json.dumps(C.compare(docs, REAL), sort_keys=True)
