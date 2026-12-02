# SPDX-License-Identifier: Apache-2.0
"""D-453: the multi-system round report of a stack of three jobs (four systems: ClickHouse, OS-OPT and two OS-GEN
domains) on synthetic merged reports: job 3 is derived from job 2's report (another run and domain, r8g.4xlarge data
nodes, its own os_system name, OpenSearch latencies scaled by a fixed factor), and every job names its system."""
from __future__ import annotations

import json
import re

import pytest

from obench.report import threesys, threesyscheck

from test_combined_three import built  # noqa: F401  (the synthetic stack data)
from test_threesys import three_sys  # noqa: F401

F = 0.5                      # job 3's OpenSearch latencies are job 2's times F
NAMES = {1: "OS-OPT", 2: "OS-GEN (or2.4xlarge)", 3: "OS-GEN (r8g.4xlarge)"}


def _scale_q(c, f):
    for k in ("ratio", "lo", "hi"):
        if c.get(k) is not None:
            c[k] *= f


def job3(doc: dict, f: float = F) -> dict:
    """Job 3 from job 2's merged report: run id and domain renamed, r8g.4xlarge.search data nodes, every OpenSearch
    latency of TC-SER-01 and the medians times f (job 3's own scoring scaled to match)."""
    run2 = doc["runs"][0]["run_id"]
    run3 = run2 + "-g8"
    t = json.dumps(doc).replace(run2, run3)
    d = json.loads(t)
    for q, v in d["merged"]["queries"].items():
        if v.get("os_ms") is not None:
            v["os_ms"] *= f
    for q, by in (d["tests"]["per_test"].get("TC-SER-01") or {}).items():
        rr = (((by or {}).get("os") or {}).get("rounds") or {}).get("1")
        if rr:
            rr["ms"] = [round(x * f, 2) for x in rr.get("ms") or []]
            for k in ("p50", "p90", "p99", "max"):
                if rr.get(k) is not None:
                    rr[k] *= f
    for c in d["summary"]["runs"][run3]["queries"].values():
        _scale_q(c, f)
    ov = d["runs"][0]["overall"]
    for k in ("geomean", "lo", "hi"):
        if ov.get(k) is not None:
            ov[k] *= f
    o = d["systems"]["hardware"][run3].setdefault("os", {})
    dc = o.setdefault("domain_config", {})
    dc.setdefault("data_nodes", {})["instance_type"] = "r8g.4xlarge.search"
    o["domain"] = "obench-test-g8"
    return d


def _named(p, j):
    doc = json.loads((p / "campaign-report.json").read_text())
    doc["systems"]["os_system"] = {doc["runs"][0]["run_id"]: NAMES[j]}
    (p / "campaign-report.json").write_text(json.dumps(doc))


@pytest.fixture(scope="module")
def four_sys(three_sys, tmp_path_factory):  # noqa: F811
    import shutil
    tmp = tmp_path_factory.mktemp("four-sys")
    dirs = []
    for j, src in ((1, three_sys["dirs"]["XS"]), (2, three_sys["dirs"]["XS-GEN"]), (3, three_sys["dirs"]["XS-GEN"])):
        p = tmp / ("camp-xs" + {1: "", 2: "-gen", 3: "-gen8"}[j])
        shutil.copytree(src, p)
        if j == 3:
            doc = job3(json.loads((p / "campaign-report.json").read_text()))
            (p / "campaign-report.json").write_text(json.dumps(doc))
        _named(p, j)
        dirs.append(p)
    logs = []
    rc = threesys.write_n([str(x) for x in dirs], str(tmp / "out"), log=logs.append)
    return {"tmp": tmp, "dirs": dirs, "out": tmp / "out", "rc": rc, "logs": logs}


def _M(t):
    return json.loads((t["out"] / "report-4sys.json").read_text())


def test_four_systems_are_built_and_checked_with_no_difference(four_sys):
    assert four_sys["rc"] == 0, four_sys["logs"]
    names = sorted(p.name for p in four_sys["out"].iterdir())
    assert names == ["check.json", "concise.html", "index.html", "report-4sys.json"]
    chk = json.loads((four_sys["out"] / "check.json").read_text())
    assert chk["differences"] == 0 and chk["values"] > 1000


def test_systems_pairs_and_names_come_from_the_records(four_sys):
    M = _M(four_sys)
    assert M["nsys"] == 4 and M["systems"]["sys"] == ["ch", "opt", "gen", "os3"]
    assert M["systems"]["ctl"] == ["ch2", "ch3"]
    assert ["%s_%s" % tuple(p) for p in M["systems"]["pairs"]] == [
        "opt_ch", "gen_ch", "os3_ch", "gen_opt", "os3_opt", "os3_gen"]
    assert sorted(M["pairs"]) == sorted(["opt_ch", "gen_ch", "os3_ch", "gen_opt", "os3_opt", "os3_gen"])
    assert M["sides"]["os3_ch"] == ["os3", "ch3"] and M["sides"]["gen_ch"] == ["gen", "ch2"]
    assert {k: v["short"] for k, v in M["names"].items() if k in ("opt", "gen", "os3")} == {
        "opt": NAMES[1], "gen": NAMES[2], "os3": NAMES[3]}
    page = (four_sys["out"] / "concise.html").read_text()
    assert "camp-xs-4SYS: ClickHouse, OS-OPT, OS-GEN (or2.4xlarge) and OS-GEN (r8g.4xlarge)" in page
    assert "OS-GEN (r8g.4xlarge) vs OS-GEN (or2.4xlarge)" in page


def test_job_3s_own_pair_is_its_two_system_scoring_and_the_cross_pair_moves(four_sys):
    M = _M(four_sys)
    d3 = json.loads((four_sys["dirs"][2] / "campaign-report.json").read_text())
    assert M["pairs"]["os3_ch"]["geo"] == d3["runs"][0]["overall"]["geomean"]
    for q in M["pairs"]["os3_gen"]["queries"]:           # job 3 is job 2 at half the latency
        assert M["queries"][q]["cmp"]["os3_gen"]["ratio"] == pytest.approx(F, rel=1e-9)
    assert M["pairs"]["os3_gen"]["count"]["os3"] == M["pairs"]["os3_gen"]["n"] > 0


def test_every_pair_has_a_view_and_the_selector_stays_css_only(four_sys):
    page = (four_sys["out"] / "index.html").read_text()
    for v in ("all", "opt_ch", "gen_ch", "os3_ch", "gen_opt", "os3_opt", "os3_gen"):
        assert 'data-view="%s"' % v in page
    assert "<script" not in page
    assert "nth-of-type(7):checked~div.panel:nth-of-type(7)" in page
    assert "Stability control: ClickHouse timed again in job 3" in page


def test_the_check_finds_a_planted_error_in_job_3(four_sys):
    pages = {"concise": (four_sys["out"] / "concise.html").read_text()}
    fs = [str(p / "campaign-report.json") for p in four_sys["dirs"]]
    k = re.search(r'data-k="(c\|q\|[^"|]+\|os3_gen\|r95)" data-v="([^"]+)"', pages["concise"])
    bad = pages["concise"].replace('data-k="%s" data-v="%s"' % k.groups(),
                                   'data-k="%s" data-v="%s"' % (k.group(1), float(k.group(2)) * 1.01))
    res = threesyscheck.check({"concise": bad}, *fs)
    assert res["differences"] >= 1 and any(d["key"] == k.group(1) for d in res["diffs"])


def test_names_must_differ(four_sys, tmp_path):
    import shutil
    dirs = []
    for i, p in enumerate(four_sys["dirs"]):
        q = tmp_path / p.name
        shutil.copytree(p, q)
        if i == 2:
            doc = json.loads((q / "campaign-report.json").read_text())
            doc["systems"]["os_system"] = {doc["runs"][0]["run_id"]: NAMES[2]}
            (q / "campaign-report.json").write_text(json.dumps(doc))
        dirs.append(str(q))
    with pytest.raises(ValueError, match="both named"):
        threesys.write_n(dirs, str(tmp_path / "o"))


def test_without_os_system_a_two_job_stack_is_unchanged(three_sys):
    M = json.loads((three_sys["out"] / "report-3sys.json").read_text())
    assert "names" not in M and "nsys" not in M and M["kind"] == "three-system-round"
