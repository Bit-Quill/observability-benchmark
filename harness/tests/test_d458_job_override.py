# SPDX-License-Identifier: Apache-2.0
"""D-458: a job's own load-setting override (D-455, `params.loader_override`, in the run env `loader` from the run's
start) is named as the job's, not as a rerun's, and only for OpenSearch loads: every key of
loadoverride.LOADER_OVERRIDE is an OpenSearch loader setting, so a ClickHouse load unit, whose load result copies the
run env's loader keys into its loader_setting, never has a request. A rerun's override (the attempt record holds
`loader_override`, D-437) keeps its texts and JSON, also when it runs on top of a job's own override."""
from __future__ import annotations

import html as H
import json
import re
import shutil

import test_reports as TR
from obench import loadapplied
from obench.report import campaign as rcampaign, threesys
from obench.report.campaign_tests import override_text
from test_combined_three import built  # noqa: F401  (the synthetic data the three-system fixture builds on)
from test_threesys import three_sys  # noqa: F401

IS = {"index.append_only.enabled": "true", "index.routing.allocation.total_primary_shards_per_node": "1"}
JOB = {"os_bulk_mb": 16, "os_index_settings": IS}
LS = {"os_procs": 96, "bulk_mb": 10}
IS_TEXT = ("index settings added to every index the load created: index.append_only.enabled = true, "
           "index.routing.allocation.total_primary_shards_per_node = 1")
JOB_TEXT = "OpenSearch bulk size 16 MB (instead of the frozen loader setting's); " + IS_TEXT


def _text(p) -> str:
    return H.unescape(re.sub(r"<[^>]+>", "", p.read_text())).replace("\xa0", " ")


def _build(tmp_path, monkeypatch, job=JOB, rerun=None, applied=True):
    """The synthetic two-round campaign (test_reports._build) whose round 2 run has a job's own override `job` in
    its run env and in both load units' loader_setting (as the loaders record a run env `loader`), and `rerun` in
    the OpenSearch load unit's attempt record (a rerun on top). `applied`: the OpenSearch clients' and the created
    indices' own records show the override."""
    orig = TR.make_unit
    from obench.report import model
    orig_scored = model.RunModel.scored_result
    def unit(run, name, res, status="done", typ="serial"):
        if name in ("r2-TC-ING-01-os", "r2-TC-ING-01-ch"):
            res = dict(res, loader_setting=dict(LS, **(job or {}), **(rerun or {})))
        orig(run, name, res, status, typ)
        if name in ("r2-TC-ING-01-os", "r2-TC-ING-01-ch"):
            # the round in the attempt manifest, as the conductor writes it, so the run summary reads both loads
            am = json.loads((run / name / "a1" / "manifest.json").read_text())
            (run / name / "a1" / "manifest.json").write_text(json.dumps(dict(am, round=2)))
        if name == "r2-TC-ING-01-os":
            if job:
                env = json.loads((run / "env.redacted.json").read_text())
                env["loader"] = dict(LS, **job)
                (run / "env.redacted.json").write_text(json.dumps(env))
            if rerun:
                m = json.loads((run / name / "manifest.json").read_text())
                m["attempts"][-1]["loader_override"] = rerun
                (run / name / "manifest.json").write_text(json.dumps(m))
            ov = dict(job or {}, **(rerun or {}))
            TR._client_jobs(run / name / "a1", {k: v for k, v in ov.items() if k != "os_index_settings"},
                            index_settings=ov.get("os_index_settings") if applied else None,
                            write_override=applied, bulks={"cli-a": (300, 0), "cli-b": (1500, 2)})
    monkeypatch.setattr(TR, "make_unit", unit)
    # the synthetic runs record no gate verdicts, so the run summary would score no load: it reads every load here
    from obench.report import model
    monkeypatch.setattr(model.RunModel, "scored_result",
                        lambda self, t, s, r: (self.unit(t, s, r) or {}).get("result") if t == "TC-ING-01" else
                        orig_scored(self, t, s, r))
    out = TR._build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    run = next(r for r in doc["runs"] if r["run_id"] == "rs-b1")
    return out, doc, run


def _stack_cell(run) -> str:
    row = rcampaign._stack_rows([dict(run, overall={}, record={"loader_setting": LS}, stack="s1", ingest={},
                                      service_software=None, invalid_units=[])])[0]
    return H.unescape(next(c for c in row if isinstance(c, str) and "os_procs" in c))


def test_d458_a_jobs_own_override_is_named_as_the_jobs_and_only_for_opensearch(tmp_path, monkeypatch):
    out, doc, run = _build(tmp_path, monkeypatch)
    ing = doc["tests"]["per_test"]["TC-ING-01"]
    r2 = ing["os"]["rounds"]["2"]
    assert r2["loader_override"] == JOB and r2["loader_override_source"] == "job"
    assert "loader_override_not_applied" not in r2
    assert not {k for k in ing["ch"]["rounds"]["2"] if k.startswith("loader_override")}
    assert not {k for k in ing["os"]["rounds"]["1"] if k.startswith("loader_override")}
    assert doc["tests"]["per_test"]["TC-STO-01"]["append_only"] == [["os", 2]]
    assert doc["tests"]["per_test"]["TC-STO-01"]["append_only_job"] == [["os", 2]]
    # the run summary in campaign-report.json: the OpenSearch load only, marked as the job's
    assert run["load_overrides"] == {"os|2": JOB} and run["load_overrides_source"] == {"os|2": "job"}
    assert "load_overrides_not_applied" not in run
    note = ("Load settings set for the job (D-455): round 2, OS-OPT: " + JOB_TEXT + ". Every load of the job ran "
            "with them from its first attempt; every other load setting is the frozen loader setting")
    for f in ("index.html", "concise.html"):
        t = _text(out / f)
        assert note in t, f
        assert "Load settings changed for a rerun" not in t and "for a rerun but not applied" not in t, f
        assert "CH: OpenSearch" not in t and "CH: index settings" not in t, f
        assert "(a rerun's load-setting override)" not in t, f
    # the storage note (the synthetic concise view has no storage section; both views render append_only_html)
    assert "Append-only indices (D-446): round 2, OS-OPT (the job's own load settings, D-455) ran with " \
           "index.append_only.enabled true" in _text(out / "index.html")
    assert "OS-OPT round 2: OpenSearch bulk size 16 MB (instead of the frozen loader setting's)" in _text(
        out / "index.html")
    cell = _stack_cell(run)
    assert cell.startswith("bulk_mb 10; os_procs 96; set for the job's loads (D-455): OS-OPT round 2: " + JOB_TEXT), \
        cell
    assert "rerun" not in cell and "CH round" not in cell
    # the state of each load unit, as the run summary reads it
    rd = next(p for p in tmp_path.rglob("rs-b1") if (p / "r2-TC-ING-01-ch").is_dir())
    res = lambda s: json.loads((rd / ("r2-TC-ING-01-%s" % s) / "a1" / "result.json").read_text())   # noqa: E731
    assert rcampaign.load_override_state(str(rd), "ch", 2, res("ch")) is None
    st = rcampaign.load_override_state(str(rd), "os", 2, res("os"))
    assert st["applied"] == JOB and st["source"] == "job"


def test_d458_a_jobs_own_override_not_applied_is_named_as_the_jobs(tmp_path, monkeypatch):
    out, doc, run = _build(tmp_path, monkeypatch, applied=False)
    ing = doc["tests"]["per_test"]["TC-ING-01"]
    r2 = ing["os"]["rounds"]["2"]
    assert "loader_override" not in r2 and r2["loader_override_source"] == "job"
    assert r2["loader_override_not_applied"]["not_applied"] == JOB
    assert not {k for k in ing["ch"]["rounds"]["2"] if k.startswith("loader_override")}
    assert "append_only" not in (doc["tests"]["per_test"].get("TC-STO-01") or {})
    assert run["load_overrides_not_applied"] == {"os|2": JOB} and run["load_overrides_source"] == {"os|2": "job"}
    assert "load_overrides" not in run
    text = ("Load settings set for the job but not applied (D-448): round 2, OS-OPT: " + JOB_TEXT + " was set for "
            "the job (D-455) and not applied: the loader code of that attempt did not pass it to the clients "
            "(D-447); the created-indices record of that attempt does not show the index settings. The load ran "
            "with the frozen loader setting's OpenSearch bulk size and the layout's index settings instead.")
    for f in ("index.html", "concise.html"):
        t = _text(out / f)
        assert text in t, f
        assert "Load settings changed for a rerun" not in t and "for a rerun but not applied" not in t, f
        assert "Load settings set for the job (D-455)" not in t, f
        assert "round 2, CH" not in t, f
    cell = _stack_cell(run)
    assert "; set for the job's loads, not applied, the load ran with the setting above (D-448): OS-OPT round 2: " \
           "OpenSearch bulk size 16 MB (instead of the frozen loader setting's)" in cell, cell
    assert "rerun" not in cell and "CH round" not in cell


def test_d458_a_reruns_override_keeps_the_rerun_wording(tmp_path, monkeypatch):
    rr = {"os_bulk_mb": 16, "os_bulk_resend_cap": 1000}
    out, doc, run = _build(tmp_path, monkeypatch, job=None, rerun=rr)
    r2 = doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["2"]
    assert r2["loader_override"] == rr and "loader_override_source" not in r2
    assert run["load_overrides"] == {"os|2": rr} and "load_overrides_source" not in run
    note = ("Load settings changed for a rerun (D-437): round 2, OS-OPT: OpenSearch bulk size 16 MB (instead of the "
            "job's); OpenSearch bulk re-send cap per client 1000")
    for f in ("index.html", "concise.html"):
        t = _text(out / f)
        assert note in t, f
        assert "Load settings set for the job" not in t, f
    assert _stack_cell(run).startswith("bulk_mb 10; os_procs 96; applied to a rerun's load (D-437, D-446): OS-OPT "
                                       "round 2: OpenSearch bulk size 16 MB (instead of the job's)")


def test_d458_a_rerun_on_top_of_a_jobs_override_is_named_as_the_reruns(tmp_path, monkeypatch):
    out, doc, run = _build(tmp_path, monkeypatch, rerun={"os_bulk_resend_cap": 1000})
    ing = doc["tests"]["per_test"]["TC-ING-01"]
    r2 = ing["os"]["rounds"]["2"]
    assert r2["loader_override"] == dict(JOB, os_bulk_resend_cap=1000) and "loader_override_source" not in r2
    assert not {k for k in ing["ch"]["rounds"]["2"] if k.startswith("loader_override")}
    assert "load_overrides_source" not in run and set(run["load_overrides"]) == {"os|2"}
    assert doc["tests"]["per_test"]["TC-STO-01"]["append_only"] == [["os", 2]]
    assert "append_only_job" not in doc["tests"]["per_test"]["TC-STO-01"]
    for f in ("index.html", "concise.html"):
        t = _text(out / f)
        assert "Load settings changed for a rerun (D-437): round 2, OS-OPT: OpenSearch bulk size 16 MB (instead " \
               "of the job's); OpenSearch bulk re-send cap per client 1000" in t, f
        assert "Load settings set for the job" not in t and "round 2, CH" not in t, f


def test_d458_the_source_and_the_system_rules():
    assert loadapplied.requested_for("ch", {"loader_setting": dict(LS, **JOB)}, {}) == {}
    assert loadapplied.requested_for("os", {"loader_setting": dict(LS, **JOB)}, {}) == JOB
    assert loadapplied.source("/nonexistent", {}) == "rerun"
    assert loadapplied.source("/nonexistent", {"loader_override": {"os_bulk_mb": 16}}) == "rerun"
    assert override_text({"os_bulk_mb": 16}) == "OpenSearch bulk size 16 MB (instead of the job's)"
    assert override_text({"os_bulk_mb": 16}, "job") == "OpenSearch bulk size 16 MB (instead of the frozen loader " \
                                                       "setting's)"
    from obench.report.campaign_tests import append_only_html
    t = H.unescape(re.sub(r"<[^>]+>", "", append_only_html([("os", 1), ("os", 2)], job=[("os", 1)])))
    assert t.startswith("Append-only indices (D-446): round 1, OS-OPT (the job's own load settings, D-455); round 2, "
                        "OS-OPT (a rerun's load-setting override) ran with index.append_only.enabled true:"), t
    assert t.endswith("not those of an index loaded without that setting.")
    assert "(a rerun's load-setting override): such an index" in append_only_html([("os", 1)])


def _nsys(three_sys, tmp_path, edit):  # noqa: F811
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    for d in (a, b):
        f = d / "campaign-report.json"
        doc = json.loads(f.read_text())
        edit(doc, d is b)
        f.write_text(json.dumps(doc))
    assert threesys.write(str(a), str(b), str(tmp_path / "out"), log=lambda s: None) == 0
    return (json.loads((tmp_path / "out" / "report-3sys.json").read_text()),
            {n: _text(tmp_path / "out" / n) for n in ("concise.html", "index.html")})


def test_d458_n_system_page_names_a_jobs_own_override_and_nothing_for_clickhouse(three_sys, tmp_path):  # noqa: F811
    def edit(doc, gen):
        ing = doc["tests"]["per_test"]["TC-ING-01"]
        # a merged report built before D-458 named the ClickHouse load too: the N-system model drops it
        ing["ch"]["rounds"]["1"]["loader_override"] = JOB
        if gen:
            ing["os"]["rounds"]["1"].update(loader_override=JOB, loader_override_source="job")
            doc["tests"]["per_test"].setdefault("TC-STO-01", {}).update(append_only=[["os", 1]],
                                                                       append_only_job=[["os", 1]])
    M, pages = _nsys(three_sys, tmp_path, edit)
    assert not M["load_errors"]["ch"]["override"] and "override_source" not in M["load_errors"]["ch"]
    gen = next(s for s, v in M["load_errors"].items() if v.get("override"))
    assert M["load_errors"][gen]["override_source"] == {"1": "job"}
    assert M["storage"][gen]["append_only_job"] == [1]
    for name, t in pages.items():
        assert "Load settings set for the job (D-455): \u25b2 OS-GEN, round 1: " + JOB_TEXT in t, name
        assert "Load settings changed for a rerun" not in t and "for a rerun but not applied" not in t, name
        assert "CH, round 1" not in t, name
        assert "Append-only indices (D-446): \u25b2 OS-GEN, round 1 (the job's own load settings, D-455) ran with " \
               "index.append_only.enabled true" in t, name


def test_d458_n_system_page_names_a_jobs_own_override_not_applied(three_sys, tmp_path):  # noqa: F811
    na = {"requested": {"os_bulk_mb": 16}, "applied": {}, "not_applied": {"os_bulk_mb": 16}, "reason": "not_passed",
          "clients": {"cli-a": {"requests": 300, "resent": 0, "d176_cap": 10}}}

    def edit(doc, gen):
        ing = doc["tests"]["per_test"]["TC-ING-01"]
        ing["ch"]["rounds"]["1"]["loader_override_not_applied"] = na
        if gen:
            ing["os"]["rounds"]["1"].update(loader_override_not_applied=na, loader_override_source="job")
    M, pages = _nsys(three_sys, tmp_path, edit)
    assert not M["load_errors"]["ch"]["not_applied"]
    for name, t in pages.items():
        assert "Load settings set for the job but not applied (D-448): \u25b2 OS-GEN, round 1: OpenSearch bulk size " \
               "16 MB (instead of the frozen loader setting's) was set for the job (D-455) and not applied" in t, name
        assert "The load ran with the frozen loader setting's OpenSearch bulk size instead." in t, name
        assert "Load settings changed for a rerun" not in t and "for a rerun but not applied" not in t, name
        assert "CH, round 1" not in t, name
