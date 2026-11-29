# SPDX-License-Identifier: Apache-2.0
"""The merged campaign report shows every test that ran (obench.report.campaign_tests), on synthetic run folders."""
import json
import math
import re

import yaml

from obench.report import campaign_tests as CT


def unit(run, name, res, status="done", typ="serial", attempts=None, params=None, gates_failed=()):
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


def main_run(tmp, rid, r, p50, rows_s, knee2s):
    run = tmp / "runs" / rid
    run.mkdir(parents=True)
    (run / "versions.lock.json").write_text(json.dumps({"plan": {"name": "p1-nr1-single-M"}}))
    (run / "env.redacted.json").write_text(json.dumps({"prices": {"os": 5.0, "ch": 2.5, "client": 1.0},
                                                       "clients": [{}, {}]}))
    (run / "report").mkdir()
    (run / "report" / "index.html").write_text("<p>round report %s</p>" % rid)
    for s in ("os", "ch"):
        unit(run, "r%d-TC-SER-01-%s" % (r, s), ser(p50 * (2 if s == "os" else 1)), params={"max_iter": 20})
        unit(run, "r%d-TC-ING-01-%s" % (r, s), {"rows": 1000, "seconds": 10.0, "rows_per_s": rows_s,
                                                 "identity": {"t": True}, "targets": {"t": {"rows": 1000}}},
             typ="ingest")
        unit(run, "r%d-TC-STO-01-%s" % (r, s), {"targets": {"t": {"bytes": 120000000000, "bytes_per_row": 120.0,
                                                                   "ratio_vs_parquet": 2.0}}}, typ="storage")
        unit(run, "r%d-TC-CON-04-%s" % (r, s), {"slo_p99_ms": 2000, "reading": {"max_rate_at_slo": knee2s}},
             typ="sweep")
    unit(run, "r%d-TC-ENV-03-ch" % r, {"qualified": True, "evidence": {"nodes": {"ch-1": {
        "host": "ip-10-0-0-1.x.compute.internal", "sent_gbps": 14.9, "received_gbps": 14.8, "retransmits": 0}}}},
        typ="qualify")
    unit(run, "r%d-TC-VAL-01-both" % r, {"counts": {"match": 25}, "scored": ["QA1"]}, typ="validate", attempts=[
        {"attempt": 1, "status": "done", "superseded": {"reason": "D-81: re-scored"}},
        {"attempt": 2, "status": "done", "derived_from": 1}])
    return run


def campaign(tmp):
    mains = [main_run(tmp, "rx-a1", 1, 10.0, 100.0, 1.0), main_run(tmp, "ry-a1", 2, 40.0, 400.0, 2.0)]
    posts = []
    for m, r, knee in ((mains[0], 1, 12.0), (mains[1], 2, 14.0)):
        tp = m.parent / (m.name + "-tp2")
        unit(tp, "r%d-TC-CON-04-os" % r, {"knee_target": {"knee_p99_ms": 5000}, "reading": {"max_rate_at_slo": knee}},
             typ="sweep")
        posts.append(tp)
    old = mains[0].parent / "rx-a1-tp"                    # the D-79 post-plan, replaced: found beside the main run
    unit(old, "r1-TC-CON-04-os", {"slo_p99_ms": 2000, "reading": {"max_rate_at_slo": 0.5}}, status="invalid",
         typ="sweep", gates_failed=["G-06"])
    (old / "SUPERSEDED.json").write_text(json.dumps({"label": "superseded (D-80)", "reason": "post-plan replaced"}))
    return mains, posts


def test_every_test_per_round_merged_with_panels_reports_and_not_run(tmp_path):
    mains, posts = campaign(tmp_path)
    out = tmp_path / "out"
    ct = CT.build([str(m) for m in mains], [str(p) for p in posts], [], str(out), method={"serial": "hot runs"})
    d = ct["data"]
    assert d["tests_ran"][:4] == ["TC-ENV-03", "TC-ING-01", "TC-STO-01", "TC-VAL-01"]
    s = d["per_test"]["TC-SER-01"]["QA1"]["ch"]
    assert s["rounds"]["1"]["p50"] == 10.0 and abs(s["geomean_p50"] - 20.0) < 1e-9 and s["spread_p50"] == 4.0
    assert d["per_test"]["TC-ING-01"]["os"]["mean_rows_per_s"] == 250.0
    assert d["per_test"]["TC-STO-01"]["os/t"]["rounds"]["1"]["gb"] == 120.0        # GB, never a 12-digit number
    html = "".join(h for _, _, h in ct["head"] + ct["tail"]) + ct["panels"]
    assert " / p90 " in html and "(n=20)" in html                                    # D-201: 20 samples, a p90
    assert 'id="t-TC-SER-01"' in html and "Runs each query alone" in html and "hot runs" in html
    assert '<a href="#t-TC-ING-01">TC-ING-01</a>' in html
    assert "compute.internal" not in html and "ip-10-0-0-1" not in json.dumps(d)
    # each round's report copied and linked
    assert (out / "round-rx-a1.html").read_text() == "<p>round report rx-a1</p>"
    assert 'href="round-ry-a1.html"' in html and d["round_reports"][1]["round"] == 2
    # the full plan's tests that did not run, with the reason
    nr = {x["test"]: x["reason"] for x in d["not_run"]}
    assert "TC-SCL-01" in nr and "D-78" in nr["TC-SCL-01"] and "2.5 h" in nr["TC-CON-05"]
    assert "logs and spans" in nr["TC-CON-01"] and "TC-SER-01" not in nr
    # the D-80 rerun is current; the 2 s main attempt and the D-79 post-plan are superseded
    cur = {(u["round"], u["test"], u["system"]): u["run"] for u in d["gates"]["units"]}
    assert cur[(1, "TC-CON-04", "os")] == "rx-a1-tp2" and cur[(1, "TC-CON-04", "ch")] == "rx-a1"
    sup = {(x["round"], x["run"]) for x in d["superseded"] if x["unit"] == "r1-TC-CON-04-os"}
    assert sup == {(1, "rx-a1"), (1, "rx-a1-tp")}
    assert "Superseded attempts (not scored)" in ct["superseded_html"] and "post-plan replaced" in ct["superseded_html"]
    attempts = dict((a, h) for a, _, h in ct["tail"])["attempts"]
    assert "D-81: re-scored" in attempts and "rx-a1-tp" in attempts
    cost = d["cost"]["1"]
    assert cost["usd_per_h"] == 9.5 and abs(cost["queries_per_usd_at_knee"]["os"] - 12.0 * 3600 / 5.0) < 1e-6
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", json.dumps(d))


def _set_status(run, name, status, result):
    p = run / name / "manifest.json"
    top = json.loads(p.read_text())
    top["attempts"][-1]["status"] = status
    p.write_text(json.dumps(top))
    (run / name / "a1" / "result.json").write_text(json.dumps(result))


def test_merged_values_and_cost_use_only_units_that_ended_as_done(tmp_path):
    from obench.catalog import REPO_ROOT
    from obench.report.explain import Explainer
    mains, posts = campaign(tmp_path)
    # round 2 of CH: the sweep failed (D-77), the ingest and the serial run are invalid, each with an outlier
    _set_status(mains[1], "r2-TC-CON-04-ch", "failed", {"slo_p99_ms": 2000, "reading": {"max_rate_at_slo": 500.0}})
    _set_status(mains[1], "r2-TC-ING-01-ch", "invalid", {"rows_per_s": 4000.0, "targets": {}})
    _set_status(mains[1], "r2-TC-SER-01-ch", "invalid", ser(400.0))
    # every round of OS-OPT's sweep failed
    for p, r in zip(posts, (1, 2)):
        _set_status(p, "r%d-TC-CON-04-os" % r, "failed", {"knee_target": {"knee_p99_ms": 5000},
                                                         "reading": {"max_rate_at_slo": 12.0}})
    ct = CT.build([str(m) for m in mains], [str(p) for p in posts], [], str(tmp_path / "out"))
    pt, cost = ct["data"]["per_test"], ct["data"]["cost"]
    assert pt["TC-ING-01"]["ch"]["rounds"]["2"]["rows_per_s"] == 4000.0         # still shown per round
    assert pt["TC-ING-01"]["ch"]["mean_rows_per_s"] == 100.0 and pt["TC-ING-01"]["os"]["mean_rows_per_s"] == 250.0
    assert pt["TC-SER-01"]["QA1"]["ch"]["geomean_p50"] == 10.0
    assert pt["sweeps"]["TC-CON-04"]["ch"]["merged"]["geomean_knee_rps"] == 1.0
    assert "merged" not in pt["sweeps"]["TC-CON-04"]["os"]
    assert cost["2"]["queries_per_usd_at_knee"]["ch"] is None and cost["2"]["ingest_usd_per_1b_rows"]["ch"] is None
    knees = Explainer(REPO_ROOT, json.loads(json.dumps({"tests": ct["data"]})), {})._knee_table()
    assert "not scored: no round ended as done" in knees and "no knee: no rate met the target" not in knees


def test_a_knee_from_a_sweep_that_did_not_end_as_done_is_marked_and_not_merged():
    from obench.catalog import REPO_ROOT
    from obench.report import readings, readings_html
    from obench.report.explain import Explainer

    def sweep(rnd, rps, status):
        steps = [{"step": "25%", "offered_rps": rps, "achieved_rps": rps, "p99_ms": 500.0, "error_rate": 0.0},
                 {"step": "100%", "offered_rps": 4 * rps, "achieved_rps": 4 * rps, "p99_ms": 5000.0, "error_rate": 0.0}]
        return {"type": "sweep", "test": "TC-CON-01", "system": "ch", "round": rnd, "status": status, "params": {},
                "result": {"mix": "M-SRE", "slo_p99_ms": 1000, "steps": steps}}
    kn = readings.knees([sweep(1, 50.0, "done"), sweep(2, 500.0, "failed")])
    ch = kn["M-SRE"]["systems"]["ch"]
    assert ch["1"]["scored"] and not ch["2"]["scored"]
    assert math.isclose(ch["merged"]["1000"]["geomean_knee_rps"], 50.0)
    ex = Explainer(REPO_ROOT, json.loads(json.dumps({"readings": {"knees": kn}})), {})
    cell = re.sub(r"<[^>]+>", "", readings_html.knee_cell(ex, "M-SRE", "ch", "1000"))
    assert cell == "50.00 / 500 (not scored)"


def test_the_merged_report_keeps_its_sections_and_adds_the_new_ones(tmp_path):
    from obench.report.campaign import build_campaign
    mains, posts = campaign(tmp_path)
    for m in mains:
        (m / "report" / "report.json").write_text(json.dumps({"suites": {"Q": {"geomean": 2.0}},
                                                               "overall": {"geomean": 2.0}, "per_query": {}}))
    out = tmp_path / "camp"
    build_campaign([str(m) for m in mains], str(out), name="t", post_paths=[str(p) for p in posts])
    page = (out / "index.html").read_text()
    for a in ("stacks", "across", "queries", "round-reports", "tests", "throughput", "gates", "cost", "attempts",
              "not-run", "notes"):
        assert 'id="%s"' % a in page, a
    assert page.index('id="queries"') < page.index('id="tests"') < page.index('id="throughput"') \
        < page.index('id="gates"') < page.index('id="notes"')
    assert 'id="explanations"' in page and page.count('<section class="xe" id="ex-') >= 6
    doc = json.loads((out / "campaign-report.json").read_text())
    assert set(doc) == {"runs", "merged", "throughput", "answers", "notes", "rehearsal", "tests", "ch_layout", "readings",
                        "exclusions", "repro", "extra_round", "systems", "ch_system",     # D-139: the comparison
                        "validation_notes", "catalog",                         # D-189: the catalog
                        "warmup_failures",                                     # D-233
                        "setup",                                               # D-267
                        "summary",                                             # D-366
                        "ch_text_forms",                                       # D-293
                        "ch_text_decisions"}                                   # D-346
    assert [r["round"] for r in doc["throughput"]] == ["r1", "r2"] and doc["throughput"][0]["knee_rps"] == 12.0


def test_round_reports_are_published_under_the_merged_report_and_relinked(tmp_path):
    from obench.mc import publish as P
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    d = h / "www" / "reports" / "c1-v2"
    d.mkdir(parents=True)
    (d / "index.html").write_text('<a href="round-rx-a1.html#t-TC-SER-01">x</a> account 123456789012')
    (d / "campaign-report.json").write_text(json.dumps({"runs": []}))
    (d / "round-rx-a1.html").write_text("<p>round 1, ip-10-0-0-1</p>")
    b = tmp_path / "b.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}}))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, {"stacks": {}}) == []
    m = camp["merged_report"]
    assert m["rounds"] == ["reports/c1/merged-c1-v2--round-rx-a1.html"]
    idx = (tmp_path / "out" / "reports" / "merged-c1-v2.html").read_text()
    assert 'href="merged-c1-v2--round-rx-a1.html#t-TC-SER-01"' in idx and "account 123456789012" in idx   # D-191
    rr = (tmp_path / "out" / "reports" / "merged-c1-v2--round-rx-a1.html").read_text()
    assert "ip-10-0-0-1" not in rr
    from obench.mc import tunnel_server as TS
    assert TS.REP.match("/reports/c1/merged-c1-v2--round-rx-a1.html")
    from obench.mc import truthcheck as T
    shown = {"campaign": "c1", "merged_report": m}
    assert any("round report" in x for x in T.compare(shown, {}, {}, fetch_text=lambda q: "" if "round" in q else "x"))


def test_evidence_files_are_published_under_the_merged_report_and_relinked(tmp_path):
    """D-121: evidence.json (the index) and its per-round files, renamed like the round reports."""
    from obench.mc import publish as P
    from obench.mc import tunnel_server as TS
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    d = h / "www" / "reports" / "c1-v2"
    d.mkdir(parents=True)
    (d / "index.html").write_text('<a href="evidence.json">evidence.json</a>')
    (d / "campaign-report.json").write_text(json.dumps({"runs": []}))
    (d / "evidence.json").write_text(json.dumps({"files": [{"file": "evidence-rx-a1-r1.json"}]}, indent=1))
    (d / "evidence-rx-a1-r1.json").write_text(json.dumps({"sets": [], "note": "account 123456789012"}))
    b = tmp_path / "b.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}}))
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, {"stacks": {}}) == []
    assert camp["merged_report"]["evidence"] == "reports/c1/merged-c1-v2-evidence.json"
    rep = tmp_path / "out" / "reports"
    assert 'href="merged-c1-v2-evidence.json"' in (rep / "merged-c1-v2.html").read_text()
    idx = json.loads((rep / "merged-c1-v2-evidence.json").read_text())
    assert idx["files"][0]["file"] == "merged-c1-v2-evidence-rx-a1-r1.json"
    part = (rep / "merged-c1-v2-evidence-rx-a1-r1.json").read_text()
    assert "account 123456789012" in part                     # D-191: kept
    assert TS.REP.match("/reports/c1/merged-c1-v2-evidence-rx-a1-r1.json")


def test_rounded_floats():
    assert CT.rounded({"a": [1.123456789, math.inf], "b": 2}) == {"a": [1.1235, None], "b": 2}


def test_purpose_rows_find_every_id_the_appendix_finds():
    import importlib.util
    from pathlib import Path
    from obench import catalog
    from obench.report.campaign_tests import purpose_rows
    root = Path(catalog.REPO_ROOT)
    spec = importlib.util.spec_from_file_location("workloads_appendix", root / "tools" / "workloads_appendix.py")
    wa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wa)
    ours, theirs = purpose_rows(str(root)), wa.test_purpose_rows()[0]
    assert set(ours) == set(theirs) and {"TC-CON-03S", "TC-HOLD-01S", "TC-PEAK-01S"} <= set(ours)
    for tid, p in theirs.items():
        assert ours[tid]["what"] == p["what"].replace("\\|", "|") and ours[tid]["pass"] == p["pass"].replace("\\|", "|")


def test_purpose_rows_split_on_unescaped_pipes_only(tmp_path):
    from obench.report.campaign_tests import purpose_rows
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "test-purpose.md").write_text(
        "# x\n\n## 1. Tests\n\n| ID | What | Why | Pass |\n|---|---|---|---|\n"
        "| TC-CON-03S | runs a \\| b | because | G-06 |\n\n## 2. Gates\n\n| G-01 | a | b | c |\n")
    assert purpose_rows(str(tmp_path)) == {"TC-CON-03S": {"what": "runs a | b", "why": "because", "pass": "G-06"}}
