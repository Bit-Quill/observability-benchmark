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


# ------------------------------------------------------------------ the engine trigger (campreport)

def test_stack_sets_group_a_stacks_jobs_in_spec_order():
    from obench.campaign.campreport import stack_sets
    gs = ["XS", "XS-GEN", "XS-GEN8", "S-A", "S-A-GEN", "S-A-GEN8", "M-GEN"]
    assert stack_sets(gs, {}) == [("XS", ["XS", "XS-GEN", "XS-GEN8"]), ("S-A", ["S-A", "S-A-GEN", "S-A-GEN8"]),
                                  ("M-GEN", ["M-GEN"])]
    st = {"XS": "XA", "XS-GEN": "XA", "XS-B": "XA", "S": "SA", "S-X": "XA"}
    assert stack_sets(["XS", "XS-GEN", "XS-B", "S", "S-X"], st) == [
        ("XS", ["XS", "XS-GEN", "XS-B"]), ("S", ["S"]), ("S-X", ["S-X"])]


def test_engine_builds_the_four_system_report_once_every_group_is_ready(tmp_path, four_sys, monkeypatch):
    import shutil
    import types
    from obench.campaign import campreport
    from test_threesys import _Eng
    gs = ["XS", "XS-GEN", "XS-GEN8"]
    eng = _Eng(tmp_path / "home")
    eng.spec = types.SimpleNamespace(name="camp", jobs=[
        types.SimpleNamespace(id="j%d" % i, kind="round", stack="XA", params={"report_group": g})
        for i, g in enumerate(gs)])
    www = eng.home / "www" / "reports"
    www.mkdir(parents=True)
    dirs = {}
    for g, src in zip(gs, four_sys["dirs"]):
        dirs[g] = "camp-" + g
        shutil.copytree(src, www / dirs[g])
    ready = {"XS", "XS-GEN"}
    monkeypatch.setattr(campreport, "groups", lambda e: list(gs))
    monkeypatch.setattr(campreport, "get_rp", lambda e, g=None: {"state": "ready" if g in ready else "building",
                                                                  "dir": dirs.get(g)})
    assert campreport.build_threesys(eng) == []                 # XS-GEN8 still building: nothing, not a -3SYS
    assert not (www / "camp-XS-3SYS").exists() and not (www / "camp-XS-4SYS").exists()
    ready.add("XS-GEN8")
    recs = campreport.build_threesys(eng)
    assert [r["state"] for r in recs] == ["ready"], recs
    assert recs[0]["inputs"] == ["camp-XS", "camp-XS-GEN", "camp-XS-GEN8"] and recs[0]["dir"] == "camp-XS-4SYS"
    assert (www / "camp-XS-4SYS" / "report-4sys.json").is_file()
    assert campreport.build_threesys(eng) == []                 # installed by this code, no newer input


# ------------------------------------------------------------------ D-454: the campaign summary links each stack's report

def test_summary_links_each_stacks_multi_system_report(tmp_path):
    from obench.report import summary
    import test_publishing
    r = tmp_path / "in"
    a = test_publishing.make_report(r, "camp", "XS", "XS", "W1", "xs-r", 1.0, 1)
    out = tmp_path / "out"
    links = [("camp-XS-4SYS", "XS (4SYS)"), ("camp-S-A-3SYS", "S-A (3SYS)")]
    assert summary.write([str(a)], str(out), log=lambda s: None, links=links) == 0
    page = (out / "summary.html").read_text()
    assert '<a href="../camp-XS-4SYS/concise.html">XS (4SYS)</a>' in page
    assert '<a href="../camp-S-A-3SYS/index.html">full view</a>' in page
    man = json.loads((out / "summary.json").read_text())
    assert man["multi_system"][0] == {"dir": "camp-XS-4SYS", "label": "XS (4SYS)"} and man["check"]["differences"] == 0
    assert summary.write([str(a)], str(tmp_path / "o2"), log=lambda s: None) == 0       # without links: no line
    assert 'id="multi"' not in (tmp_path / "o2" / "summary.html").read_text()


def test_os_system_names_a_merged_report_from_the_records(tmp_path, monkeypatch):
    from obench.report import ossystem
    run = tmp_path / "r1"
    run.mkdir()
    assert ossystem.of_runs([{"path": str(run), "run_id": "r1"}]) == {}
    monkeypatch.setenv(ossystem.ENV_VAR, json.dumps({"r1": "OS-GEN (r8g.4xlarge)"}))
    assert ossystem.of_runs([{"path": str(run), "run_id": "r1"}]) == {"r1": "OS-GEN (r8g.4xlarge)"}
    (run / "env.redacted.json").write_text(json.dumps({"os": {"system": "OS-GEN (or2.4xlarge)"}}))
    assert ossystem.label(ossystem.of_runs([{"path": str(run), "run_id": "r1"}])) == "OS-GEN (or2.4xlarge)"
    assert ossystem.label({"a": "X", "b": "Y"}) is None


def test_a_merged_report_names_its_system_by_os_system_with_the_same_numbers(tmp_path, monkeypatch):
    """D-453: a general-engine job whose run env names its system: the merged pages and JSON say its os_system where
    they said OS-GEN, every JSON number is unchanged, and the record keeps systems.os_system."""
    import test_reports
    from test_report_osengine import _flip_build, _leaves
    gen = _flip_build(tmp_path / "gen", monkeypatch, "GENERAL")
    orig = test_reports.main_run

    def mr(tmp, rid, rnd, k):
        r = orig(tmp, rid, rnd, k)
        e = json.loads((r[0] / "env.redacted.json").read_text())
        e["os"] = {"engine_mode": "GENERAL", "system": "OS-GEN (r8g.4xlarge)"}
        (r[0] / "env.redacted.json").write_text(json.dumps(e))
        return r
    monkeypatch.setattr(test_reports, "main_run", mr)
    named = test_reports._build(tmp_path / "named")
    for f in ("index.html", "concise.html"):
        assert "OS-GEN (r8g.4xlarge)" in (named / f).read_text() and "OS-GEN (r8g.4xlarge)" not in (gen / f).read_text()
    dn = json.loads((named / "campaign-report.json").read_text())
    assert set(dn["systems"]["os_system"].values()) == {"OS-GEN (r8g.4xlarge)"}
    dn["systems"].pop("os_system")
    jg = dict(_leaves(json.loads((gen / "campaign-report.json").read_text())))
    jn = dict(_leaves(dn))
    assert sorted(v for v in jn.values() if isinstance(v, (int, float))) == sorted(
        v for v in jg.values() if isinstance(v, (int, float)))


# ------------------------------------------------------------------ D-454: the combined page of any number of systems

@pytest.fixture(scope="module")
def multi_page(tmp_path_factory):
    """Stack XS with three jobs (job 3: job 2's OpenSearch times F, its own ClickHouse control, named by os_system)
    and stack S-A with two, built with --multi from the raw records."""
    import test_combined_three as T
    from obench.report.combined import three
    tmp = tmp_path_factory.mktemp("multi")
    raw = tmp / "raw"
    data = {"XS": T._stack(tmp, raw, "st1", "XS", "XS", 1, True), "S-A": T._stack(tmp, raw, "st2", "S-A", "S", 2, False)}
    d = data["XS"]
    g8 = {q: [float(round(v * F, 3)) for v in d["gen"][q]] for q in T.QS}
    ch3 = {q: [float(round(v * 1.01, 3)) for v in d["ch"][q]] for q in T.QS}
    first = lambda h: {q: float(round(max(h[q]) * 1.5, 3)) for q in T.QS}  # noqa: E731
    run3 = "st1-r3"
    sto3 = {"os": (3500, 2200), "ch": (1000, 900)}
    T._run(raw, "st1", run3, {"os": g8, "ch": ch3}, {"os": {}, "ch": {}}, {"os": first(g8), "ch": first(ch3)},
           {"os": 0.05, "ch": 0.04}, sto3, {"os": 90.0, "ch": 900.0}, "GENERAL", ch_units=False)
    p3 = tmp / "home" / "www" / "reports" / "camp-xs-gen8" / "campaign-report.json"
    T._report(p3, run3, "st1", "XS", {"os": g8, "ch": ch3}, {"os": {}, "ch": {}}, {"os": first(g8), "ch": first(ch3)},
              {"os": 0.05, "ch": 0.04}, sto3, {"os": 90.0, "ch": 900.0}, "GENERAL", ["Q5"])
    reps = dict(d["reps"], **{"XS-GEN8": (run3, p3)})
    for g, (run, p) in reps.items():                   # D-453: every job of XS names its system
        doc = json.loads(p.read_text())
        doc.setdefault("systems", {})["os_system"] = {run: {"XS": NAMES[1], "XS-GEN": NAMES[2],
                                                            "XS-GEN8": NAMES[3]}[g]}
        if g == "XS-GEN8":           # D-463: job 3's domain on another instance type, as its run recorded it
            dc = doc["systems"]["hardware"][run]["os"]["domain_config"]
            dc["data_nodes"] = dict(dc["data_nodes"], instance_type="r8g.4xlarge.search")
        p.write_text(json.dumps(doc))
    state = {"campaign_reports": {}, "jobs": {}}
    for label, reps_ in (("XS", reps), ("S-A", data["S-A"]["reps"])):
        for g, (run, p) in reps_.items():
            jid = "job-" + g.lower()
            state["campaign_reports"][g] = {"state": "ready", "dir": p.parent.name, "built_from": {jid: {"run": run}}}
            state["jobs"][jid] = {"run": "st1" if label == "XS" else "st2"}
    (tmp / "home" / "state").mkdir(parents=True)
    (tmp / "home" / "state" / "campaign-state.json").write_text(json.dumps(state))
    logs = []
    rc = three.write3(["camp-a"], {"camp-a": str(tmp / "home")}, str(tmp / "out"), raw_dir=str(raw), fetch=False,
                      bucket="b", log=logs.append)
    return {"rc": rc, "logs": logs, "out": tmp / "out", "run3": run3}


def test_the_combined_page_compares_every_system_and_is_checked(multi_page):
    assert multi_page["rc"] == 0, multi_page["logs"][-5:]
    chk = json.loads((multi_page["out"] / "check.json").read_text())
    assert not chk["diffs"] and chk["checked"] > 1000
    M = json.loads((multi_page["out"] / "model.json").read_text())
    b = {x["label"]: x for x in M["blocks"]}
    assert b["XS"]["n_jobs"] == 3 and b["XS"]["systems"] == ["ch", "opt", "gen", "os3"]
    assert b["XS"]["pair_keys"] == ["opt_ch", "gen_ch", "os3_ch", "gen_opt", "os3_opt", "os3_gen"]
    assert b["XS"]["later"][1]["run"] == multi_page["run3"] and b["XS"]["names"]["os3"] == NAMES[3]
    assert "n_jobs" not in b["S-A"] and "names" not in b["S-A"]
    for q, x in b["XS"]["queries"].items():
        if "os3_gen" in x["cmp"]:
            assert x["cmp"]["os3_gen"]["ratio"] == pytest.approx(F, rel=1e-3)
    page = (multi_page["out"] / "summary.html").read_text()
    assert NAMES[3] in page and "not measured" in page             # S-A did not run the third system
    assert "ClickHouse, job 3" in page


def test_the_combined_page_names_each_domain_and_every_later_job(multi_page):
    """D-463: on a page of more than two jobs the set-up line and the domains table give each OpenSearch domain's own
    shape (checked), and the text names every later job, not job 2 alone."""
    import html as H
    import re
    M = json.loads((multi_page["out"] / "model.json").read_text())
    b = {x["label"]: x for x in M["blocks"]}["XS"]
    assert b["dom"]["os3"]["nodes"].startswith("3 \u00d7 r8g.4xlarge.search data nodes, 3 \u00d7 m8g.large.search")
    assert b["dom"]["opt"]["nodes"].startswith("3 \u00d7 r8g.2xlarge.search data nodes")
    nums = json.loads((multi_page["out"] / "page-numbers.json").read_text())
    keys = nums if isinstance(nums, list) else list(nums.get("numbers") or nums)
    assert any("dom" in str(k) and "nodes" in str(k) and "os3" in str(k) for k in keys)
    page = (multi_page["out"] / "summary.html").read_text()
    text = " ".join(H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<style.*?</style>|<script.*?</script>", "", page,
                                                                 flags=re.S))).split())
    assert "OpenSearch domains: OS-OPT and OS-GEN (or2.4xlarge): 3 \u00d7 r8g.2xlarge.search data nodes" in text
    assert "OS-GEN (r8g.4xlarge): 3 \u00d7 r8g.4xlarge.search data nodes" in text
    assert "Each OpenSearch domain:" not in text
    assert "OS-OPT in job 1, OS-GEN (or2.4xlarge) in job 2 and OS-GEN (r8g.4xlarge) in job 3, on the same data" in text
    for old in ("OS-GEN in job 2, on the same data", "In both jobs' records", "job 2 for OS-GEN",
                "Job 2 timed ClickHouse again", "ClickHouse (job 2) failures"):
        assert old not in text, old
    assert "Every later job times ClickHouse again" in text and "Every later job timed ClickHouse again" in text


def test_the_combined_page_headings_and_captions_fit_more_than_two_jobs(multi_page):
    """D-464: the headings, captions and method lines that described two jobs read for every job of the stack."""
    import html as H
    import re
    page = (multi_page["out"] / "summary.html").read_text()
    text = " ".join(H.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<style.*?</style>|<script.*?</script>", "", page,
                                                                 flags=re.S))).split())
    for old in ("ClickHouse measured twice", "ClickHouse twice", "Job 1 checks OS-OPT, job 2 checks OS-GEN",
                "Each stack has two OpenSearch domains", "scored on all three systems",
                "each later job ran on its own domain", "the OS-GEN ones as the three-system report's"):
        assert old not in text, old
    jobs = "OS-OPT in job 1, OS-GEN (or2.4xlarge) in job 2 and OS-GEN (r8g.4xlarge) in job 3"
    for new in ("ClickHouse measured in every job", "Each job checks its own OpenSearch system: " + jobs,
                "Each stack has one OpenSearch domain per job", "scored on all of the stack's systems",
                "every job ran on its own domain: " + jobs, "the OS-GEN ones as the per-stack multi-system report's"):
        assert new in text, new


def test_the_combined_page_declares_its_versions_and_has_a_public_copy(multi_page, tmp_path):
    """D-465: the page embeds the versions it names, so `obench report --public-copy` keeps them and writes a copy."""
    from obench.report import publiccopy
    page = (multi_page["out"] / "summary.html").read_text()
    M = json.loads((multi_page["out"] / "model.json").read_text())
    assert M["versions"] and publiccopy.versions(page) >= {x for x in json.dumps(M["versions"]).split('"')
                                                          if re.fullmatch(r"[0-9.]+", x) and x.count(".") == 3}
    out = tmp_path / "copy.html"
    assert publiccopy.main(["--public-copy", str(multi_page["out"] / "summary.html"), str(out)]) == 0
    assert out.exists()


def test_a_two_job_combined_page_keeps_its_texts(built):  # noqa: F811
    """D-463, D-464: a page of two jobs keeps the texts it had."""
    page = (built["out"] / "summary.html").read_text()
    for old in ("ClickHouse measured twice", "Job 1 checks OS-OPT, job 2 checks OS-GEN.",
                "Each stack has two OpenSearch domains of the same hardware", "scored on all three systems",
                "Each OpenSearch domain:", "job 2 ran on its own domain", "the OS-GEN ones as the three-system report's"):
        assert old in page, old
    assert "Nodes</th>" not in page and "every job ran on its own domain" not in page
    # D-466: the verdict marks, the legend and the colours of a page of two jobs are unchanged
    assert ('<span class="vd vd-ch">CH</span> ClickHouse faster, <span class="vd vd-opt">OPT</span> OS-OPT faster, '
            '<span class="vd vd-gen">GEN</span> OS-GEN faster, <span class="vd vd-nd">=</span>') in page
    assert "--os3" not in page and ">GEN.or2<" not in page


def test_each_system_of_a_multi_system_page_has_its_own_mark_and_colour(multi_page):
    """D-466: two general-engine systems get two marks (GEN.or2, GEN.r8g) and two colours; the legend names each."""
    page = (multi_page["out"] / "summary.html").read_text()
    shown = {}
    for s, mk in re.findall(r'<span class="vd vd-([a-z0-9]+)"><span class="n" data-k="[^"]*" data-v="[a-z0-9]+">([^<]*)'
                            r'</span>', page):
        shown.setdefault(s, set()).add(mk)
    assert shown.get("os3") == {"GEN.r8g"} and shown.get("gen", {"GEN.or2"}) == {"GEN.or2"}, shown
    assert ('<span class="vd vd-ch">CH</span> ClickHouse faster, <span class="vd vd-opt">OPT</span> OS-OPT faster, '
            '<span class="vd vd-gen">GEN.or2</span> OS-GEN (or2.4xlarge) faster, <span class="vd vd-os3">GEN.r8g</span> '
            'OS-GEN (r8g.4xlarge) faster, <span class="vd vd-nd">=</span>') in page
    assert ".vd-os3 { background: var(--os3); }" in page and ".sys-os3 { color: var(--os3); }" in page
    assert '<span class="vd vd-gen">GEN</span>' not in page and ">OS3<" not in page


def test_the_general_engine_marker_is_named_as_its_system(four_sys):
    """D-466: the triangle marker's name on an N-system page is its system's (OS-GEN (or2.4xlarge)), not OS-GEN."""
    from obench.report import threesys_page as TP
    TP.configure(_M(four_sys))               # every page build configures the tables again (render)
    mk = TP.Page._marker(None, "gen", 10.0)
    assert "<title>%s</title>" % NAMES[2] in mk and "<title>OS-GEN</title>" not in mk


def test_marks_that_two_systems_would_share_fall_back_to_their_keys():
    from obench.report.combined import three_page as T
    assert T.marks_of({"ch": "ClickHouse", "opt": "OS-OPT", "gen": "OS-GEN (or2.4xlarge)",
                       "os3": "OS-GEN (r8g.4xlarge)", "ch2": "ClickHouse (job 2)"}) == {
        "nd": "=", "ch": "CH", "opt": "OPT", "gen": "GEN.or2", "os3": "GEN.r8g", "ch2": "CH"}
    m = T.marks_of({"opt": "OS-OPT", "gen": "OS-GEN (r8g.4xlarge)", "os3": "OS-GEN (r8g.4xlarge)"})
    assert (m["gen"], m["os3"]) == ("GEN", "OS3")


def test_multi_is_the_three_way_option(tmp_path):
    from obench.report.combined import main
    with pytest.raises(SystemExit):
        main(["--combined", "x", "--multi", "--live", "--out", str(tmp_path)])


def test_the_publisher_publishes_an_n_system_report_and_relinks_its_job_pages(tmp_path, four_sys):
    """D-457: Mission Control publishes <campaign>-<G>-<N>SYS with its report-<n>sys.json, as it does -3SYS."""
    import shutil
    from obench.mc import publish as P
    from test_reports import home
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    shutil.copytree(four_sys["out"], h / "www" / "reports" / "c1-XS-4SYS")
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert pub.publish_merged_reports(camp, st) == []
    out = tmp_path / "out" / "reports"
    assert (out / "merged-c1-XS-4SYS.html").is_file() and (out / "merged-c1-XS-4SYS--concise.html").is_file()
    pubd, model = json.loads((out / "merged-c1-XS-4SYS.json").read_text()), _M(four_sys)
    assert pubd.pop("builder") == "[redacted]"                 # a 64-hex id, redacted like every published report
    model.pop("builder")
    assert pubd == model
    assert camp["merged_reports"][0]["dir"] == "c1-XS-4SYS"
    assert P.Publisher.nsys_data("c1-XS-3SYS") == "report-3sys.json"
    assert P.Publisher.nsys_data("c1-XS-12SYS") == "report-12sys.json"
    assert P.Publisher.nsys_data("c1-XS") is None and P.Publisher.nsys_data("c1-XS-1SYS") is None
    txt = '<a href="../c1-XS-GEN8/raw-Q38.html">x</a>'
    assert P.Publisher.sibling_relink(txt, "c1-XS-4SYS") == '<a href="merged-c1-XS-GEN8--raw-Q38.html">x</a>'
    assert P.Publisher.sibling_relink(txt, "c1-XS-GEN8") == txt
