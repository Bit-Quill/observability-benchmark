# SPDX-License-Identifier: Apache-2.0
"""D-423 to D-426: the three-system round report of one stack (obench report --three-system) on synthetic merged
reports: the refusal of a wrong pair, the pairs (each job's own scoring equal to its two-system report, OS-GEN vs
OS-OPT equal to the D-418 combined page's on the same data), the independent check (0 differences, planted errors
found), every load error shown in both views, and the CSS-only view selector."""
from __future__ import annotations

import copy
import json
import re

import pytest

from obench.cli import main as cli_main
from obench.report import threesys, threesys_page, threesyscheck
from obench.report.combined import three

from test_combined_three import built  # noqa: F401  (the D-418 page built on the same synthetic data)

LE = {"1": {"targets": {"logs": {
    "groups": [{"kind": "bulk", "status": "502", "type": "-", "count": 2, "first": "2026-12-01T09:30:45.207Z",
                "last": "2026-12-01T09:30:45.209Z", "resent": 2, "accepted_after_resend": 2, "unresolved": 0,
                "not_stored": 0, "example": "502 Bad Gateway"},
               {"kind": "item", "status": "429", "type": "es_rejected_execution_exception", "count": 7,
                "first": "2026-12-01T09:31:00.000Z", "last": "2026-12-01T09:31:02.000Z", "resent": 7,
                "accepted_after_resend": 7, "unresolved": 0, "not_stored": 0, "example": "rejected execution"}],
    "requests": [{"client": "cli-a", "started_utc": "2026-12-01T09:30:45.207Z", "elapsed_ms": 60.0,
                  "http_status": 502, "file": "part-000040.parquet", "bulk": 66, "attempt": 0, "count": 5373,
                  "outcome": "re-sent"}]}},
    "status": "done", "with_retries": {"items_resent": {"429": 7}, "items_resent_total": 7, "bulks_resent": 2,
                                       "retry_s": 8.2}}}
# D-427: the same load's first attempt, rerun in place after a whole-bulk 503 stopped it
LE_EARLIER = {"1": [{"targets": {"logs": {
    "groups": [{"kind": "bulk", "status": "503", "type": "-", "count": 1, "first": "2026-12-01T08:10:00.000Z",
                "last": "2026-12-01T08:10:00.000Z", "resent": 0, "accepted_after_resend": None, "unresolved": 1,
                "not_stored": 4100, "example": "503 Service Unavailable earlier"}],
    "requests": [{"client": "cli-b", "started_utc": "2026-12-01T08:10:00.000Z", "elapsed_ms": 12.5,
                  "http_status": 503, "file": "part-000007.parquet", "bulk": 3, "attempt": 0, "count": 4100,
                  "outcome": "load stopped", "error": "503 Service Unavailable earlier"}]}},
    "evidence": "evidence-loaderr-r1-os-run-a1.json", "status": "failed", "attempt": 1, "gates_failed": ["G-03"],
    "started": "2026-12-01T08:00:00Z", "ended": "2026-12-01T08:10:05Z"}]}


RERUN = {"round": 1, "unit": "r1-TC-ING-01-os", "test": "TC-ING-01", "system": "os", "run": "run-gen",
         "attempt": 1, "current": 2, "status": "invalid", "started": "2026-12-01T06:00:00Z",
         "ended": "2026-12-01T07:00:00Z", "gates_failed": ["G-03"],
         "why": "G-03 could not be read on logs; reloaded"}


def _sha(rel):
    import hashlib
    import os
    return hashlib.sha256(open(os.path.join(threesys.schema_root(), rel), "rb").read()).hexdigest()


SCHEMA = "clickhouse/clickstack/otel_logs.sql"
_SIDE = {"status": "ok", "http_status": 200, "error": None}
EVIDENCE_SETS = [
    {"test": "TC-VAL-01", "qid": "Q2", "literal_set": i, "literals": {"t0": "2026-01-01 00:00:0%d" % i, "window": "1h"},
     "outcome": "mismatch" if i == 1 else "match", "reason": "row 0 differs" if i == 1 else "",
     "g13": {"reason": ""}, "texts": {"os": "source = logs | where x = %d | head 10" % i,
                                      "ch": "SELECT * FROM logs WHERE x = %d LIMIT 10" % i},
     "os": dict(_SIDE, n_rows=10 + i, n_bytes=1000 + i), "ch": dict(_SIDE, n_rows=10, n_bytes=900 + i),
     "record": {"columns": ["svc", "n"], "differing_rows": 3 if i == 1 else 0,
                "rows_shown": [{"at": "row 1", "cls": "=!", "os": ["a", 5], "ch": ["a", 6]},
                               {"at": "row 2", "cls": "==", "os": ["b", 1], "ch": ["b", 1]}] if i == 1 else []},
     "raw_page": "raw-Q2.html"} for i in range(3)]


def _enrich(doc, sto, rate, load_errors=None, earlier=None):
    """What the D-418 fixture's minimal merged report leaves out and a real one holds: the drift p90 of each system,
    per-target storage, the load rounds (and load errors), and the dataset manifest."""
    run = doc["runs"][0]["run_id"]
    pt = doc["tests"]["per_test"]
    tot = {"os": pt["TC-STO-01"]["summary"]["1"]["bytes"]["os_disk"]["total"],
           "ch": pt["TC-STO-01"]["summary"]["1"]["bytes"]["ch_disk"]["total"]}
    for s in ("os", "ch"):
        for t, b in zip(("logs", "spans"), sto[s]):
            pt["TC-STO-01"]["%s/%s" % (s, t)] = {"rounds": {"1": {"gb": b / 1e9, "bytes_per_row": b / 1000,
                                                                  "ratio_vs_parquet": b / 1500}}}
        assert sum(sto[s]) == tot[s]
        pt["TC-ING-01"][s]["rounds"] = {"1": {"rows": 1000, "seconds": 1000 / rate[s], "rows_per_s": rate[s]}}
        pt["TC-ING-01"][s]["timings"] = {"1": {"logs": {"time_to_queryable_s": 1.5, "time_to_settled_s": 9.25}}}
    if load_errors:
        pt["TC-ING-01"]["os"]["load_errors"] = load_errors
    if earlier:
        pt["TC-ING-01"]["os"]["load_errors_earlier"] = earlier
    doc["systems"]["datasets"] = {k: {"manifest_sha256": "ab" * 32} for k in doc["systems"]["datasets"]}
    doc["catalog"]["categories"] = {q: ["lvl1"] for q in doc["catalog"]["titles"]}
    doc["catalog"]["order"] = ["lvl1"]
    doc["catalog"]["labels"] = {"lvl1": "Level 1"}
    return doc, run


@pytest.fixture(scope="module")
def three_sys(built, tmp_path_factory):  # noqa: F811
    tmp = tmp_path_factory.mktemp("three-sys")
    d = built["data"]["XS"]
    out = {}
    for g, sto, rate, aa, le, ea in (("XS", {"os": (3000, 2000), "ch": (1000, 900)}, {"os": 100.0, "ch": 900.0},
                                      {"os": 0.03, "ch": 0.04}, None, None),
                                     ("XS-GEN", {"os": (4000, 2500), "ch": (1000, 900)}, {"os": 80.0, "ch": 900.0},
                                      {"os": 0.06, "ch": 0.04}, LE, LE_EARLIER)):
        doc = json.loads(d["reps"][g][1].read_text())
        doc, run = _enrich(doc, sto, rate, le, ea)
        doc["summary"]["runs"][run]["aa_drift_p90"] = aa
        # D-431: the schema files the run recorded (one the code tree holds as recorded, one changed since) and a
        # value under a secret-looking name
        doc["systems"].setdefault("schemas", {})["run_schema_files"] = {"files": {
            SCHEMA: _sha(SCHEMA), "clickhouse/clickstack/otel_traces.sql": "0" * 64}}
        doc["systems"]["hardware"][run]["os"]["master_user_password"] = "s3cr3t-value"
        p = tmp / ("camp-" + g.lower())
        p.mkdir()
        (p / "campaign-report.json").write_text(json.dumps(doc))
        if g == "XS-GEN":                 # D-432: answer evidence and a raw response page beside the report
            doc["runs"][0]["serial_failures"] = {"Q4": [{                    # D-436: as a merged report records it
                "system": "os", "test": "TC-SER-01", "round": 1, "failed": 2, "total": 14, "kinds": {"timeout": 2},
                "http": [], "reasons": ["no answer within 60 s (client read timeout)"]}]}
            (p / "campaign-report.json").write_text(json.dumps(doc))
            (p / "evidence.json").write_text(json.dumps({"files": [{"file": "evidence-r1.json"}]}))
            (p / "evidence-r1.json").write_text(json.dumps({"sets": EVIDENCE_SETS}))
            (p / "raw-Q2.html").write_text("<html><body>raw Q2</body></html>")
            # D-462: a load unit rerun in place whose first attempt is not scored
            doc["tests"]["reruns"] = [RERUN]
            (p / "campaign-report.json").write_text(json.dumps(doc))
        out[g] = p
    logs = []
    rc = threesys.write(str(out["XS"]), str(out["XS-GEN"]), str(tmp / "out"), log=logs.append)
    return {"tmp": tmp, "dirs": out, "out": tmp / "out", "rc": rc, "logs": logs, "built": built}


def _M(t):
    return json.loads((t["out"] / "report-3sys.json").read_text())


def test_both_views_are_built_and_checked_with_no_difference(three_sys):
    assert three_sys["rc"] == 0, three_sys["logs"]
    chk = json.loads((three_sys["out"] / "check.json").read_text())
    M = _M(three_sys)
    assert chk["differences"] == 0 and chk["values"] == len(M["numbers"]) > 300
    assert M["check"] == {"values": chk["values"], "differences": 0, "at": M["built"], "by": "obench.report.threesyscheck"}
    for f in ("concise.html", "index.html"):
        page = (three_sys["out"] / f).read_text()
        assert "Independent check." in page and threesys_page.CHECK_MARK not in page
        assert "%d values checked, 0 differences" % chk["values"] in page


def test_query_sets_match_the_d418_page(three_sys):
    M = _M(three_sys)
    B = {x["label"]: x for x in json.loads((three_sys["built"]["out"] / "model.json").read_text())["blocks"]}["XS"]
    for s in ("ch", "opt", "gen"):
        assert M["scored"][s] == B["scored"][s], s
    assert M["three"] == B["three"] == ["Q1", "Q3", "Q6"]
    assert M["pairs"]["gen_opt"]["queries"] == B["pairs"]["gen_opt"]["queries"]
    assert M["left"]["gen"]["Q4"][0] == "failed" and M["left"]["gen"]["Q5"][0] == "answers"
    assert M["left"]["opt"]["Q2"][0] == "answers" and "Q2" not in M["left"]["ch"]


def test_os_gen_vs_os_opt_equals_the_d418_page(three_sys):
    M = _M(three_sys)
    B = {x["label"]: x for x in json.loads((three_sys["built"]["out"] / "model.json").read_text())["blocks"]}["XS"]
    for q in M["pairs"]["gen_opt"]["queries"]:
        a, b = M["queries"][q]["cmp"]["gen_opt"], B["queries"][q]["cmp"]["gen_opt"]
        assert (a["lo"], a["hi"], a["seed"], a["faster"], a["thr"]) == (b["lo"], b["hi"], b["seed"], b["faster"], b["thr"])
        assert a["ratio"] == pytest.approx(b["ratio"], rel=1e-12)
    assert M["pairs"]["gen_opt"]["geo"] == pytest.approx(B["pairs"]["gen_opt"]["geo"], rel=1e-12)
    assert M["pairs"]["gen_opt"]["count"] == B["pairs"]["gen_opt"]["count"]


def test_each_jobs_own_pair_equals_its_two_system_report(three_sys):
    M = _M(three_sys)
    for k, g in (("opt_ch", "XS"), ("gen_ch", "XS-GEN")):
        doc = json.loads((three_sys["dirs"][g] / "campaign-report.json").read_text())
        r = doc["runs"][0]
        sq = doc["summary"]["runs"][r["run_id"]]["queries"]
        P = M["pairs"][k]
        assert (P["geo"], P["lo"], P["hi"], P["n"]) == (r["overall"]["geomean"], r["overall"]["lo"],
                                                        r["overall"]["hi"], r["overall"]["n"])
        for q in P["queries"]:
            c = M["queries"][q]["cmp"][k]
            assert (c["ratio"], c["lo"], c["hi"], c["thr"]) == (sq[q]["ratio"], sq[q]["lo"], sq[q]["hi"],
                                                                sq[q]["threshold"])
            want = {"lower latency: os": P["a"], "lower latency: ch": "ch"}.get(sq[q]["reading"], "nd")
            assert c["faster"] == want


def test_the_check_finds_planted_errors(three_sys):
    pages = {"concise": (three_sys["out"] / "concise.html").read_text(),
             "full": (three_sys["out"] / "index.html").read_text()}
    f1 = str(three_sys["dirs"]["XS"] / "campaign-report.json")
    f2 = str(three_sys["dirs"]["XS-GEN"] / "campaign-report.json")
    assert threesyscheck.check(pages, f1, f2)["differences"] == 0
    bad = dict(pages)
    k1 = 'data-k="c|mx|gen|opt|geo" data-v="'
    i = bad["concise"].index(k1) + len(k1)
    j = bad["concise"].index('"', i)
    bad["concise"] = bad["concise"][:i] + repr(float(bad["concise"][i:j]) * 1.01) + bad["concise"][j:]
    bad["full"] = re.sub(r'(data-k="f\|q\|Q3\|p95\|gen" data-v="[^"]*">)[^<]*', r"\g<1>1.0", bad["full"], count=1)
    bad["full"] += '<span class="n" data-k="f|nonsense" data-v="1">1</span>'
    res = threesyscheck.check(bad, f1, f2)
    assert {d["key"] for d in res["diffs"]} == {"c|mx|gen|opt|geo", "f|q|Q3|p95|gen", "f|nonsense"}


def test_every_load_error_is_in_both_views(three_sys):
    for f in ("concise.html", "index.html"):
        page = (three_sys["out"] / f).read_text()
        assert "Load errors, both jobs" in page and "es_rejected_execution_exception" in page
        assert "502 Bad Gateway" in page and "part-000040.parquet" in page
        assert page.count("|le|gen|1|logs|g") >= 10
        # D-427: the earlier attempt of the same load, after the current one, with its status and failed gates
        assert "earlier attempt a1, failed, 2026-12-01T08:00:00Z to 2026-12-01T08:10:05Z, failed gates G-03" in page
        assert page.index("|le|gen|1|logs|g0|count") < page.index("|lee|gen|1|1|logs|g0|count")
        assert "503 Service Unavailable earlier" in page and "part-000007.parquet" in page
        assert 'data-k="%s|lee|gen|1|1|logs|g0|nst" data-v="4100"' % ("c" if f == "concise.html" else "f") in page


def test_every_unit_rerun_is_in_both_views(three_sys):
    """D-462: an earlier attempt of a unit rerun in place is named in both views with why it is not scored."""
    M = _M(three_sys)
    assert M["reruns"] == {"2": [RERUN]}
    line = ("round 1 TC-ING-01 on OpenSearch, attempt a1 invalid, 2026-12-01T06:00:00Z to 2026-12-01T07:00:00Z, "
            "gates failed G-03 (G-03 could not be read on logs; reloaded; a2 is scored)")
    for f in ("concise.html", "index.html"):
        page = (three_sys["out"] / f).read_text()
        assert "unit reruns: " + line in page, f


def test_the_check_fails_when_a_load_error_is_left_out(three_sys):
    pages = {"concise": (three_sys["out"] / "concise.html").read_text(),
             "full": (three_sys["out"] / "index.html").read_text()}
    f1 = str(three_sys["dirs"]["XS"] / "campaign-report.json")
    f2 = str(three_sys["dirs"]["XS-GEN"] / "campaign-report.json")
    cut = re.sub(r'<span class="n" data-k="c\|lee\|gen\|1\|1\|logs\|r0\|cnt"[^>]*>[^<]*</span>', "x",
                 pages["concise"])
    assert cut != pages["concise"]
    res = threesyscheck.check(dict(pages, concise=cut), f1, f2)
    assert [d["key"] for d in res["diffs"]] == ["c|lee|gen|1|1|logs|r0|cnt"] and "missing" in res["diffs"][0]


def test_the_view_selector_is_css_only(three_sys):
    for f in ("concise.html", "index.html"):
        page = (three_sys["out"] / f).read_text()
        assert "<script" not in page.lower() and " on" + "click" not in page.lower()
        sets = re.findall(r'<div class="tabs"[^>]*>(.*?)<div class="panel"', page, re.S)
        assert len(sets) >= 4
        for s in sets:
            ins = re.findall(r'<input type="radio" name="([^"]+)" id="([^"]+)"( checked)?>', s)
            assert len(ins) == 4 and ins[0][2] == " checked" and not any(x[2] for x in ins[1:])
            assert len({x[0] for x in ins}) == 1 and all('<label for="%s">' % x[1] in s for x in ins)
            assert [x[1].rsplit("-", 1)[1] for x in ins] == ["all", "opt_ch", "gen_ch", "gen_opt"]
        assert "input:nth-of-type(4):checked~div.panel:nth-of-type(4)" in page


def test_a_wrong_pair_is_refused(three_sys, tmp_path):
    d1, d2 = (str(three_sys["dirs"][g]) for g in ("XS", "XS-GEN"))
    with pytest.raises(ValueError, match="not OPTIMIZED"):
        threesys.build_model(threesys.load(d2), threesys.load(d1))
    doc = json.loads((three_sys["dirs"]["XS-GEN"] / "campaign-report.json").read_text())
    for v in doc["systems"]["datasets"].values():
        v["manifest_sha256"] = "cd" * 32
    doc["runs"][0]["stack"] = "other"
    (tmp_path / "campaign-report.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="stacks .* differ"):
        threesys.build_model(threesys.load(d1), threesys.load(str(tmp_path)))
    doc["runs"][0]["stack"] = json.loads((three_sys["dirs"]["XS"] / "campaign-report.json").read_text())[
        "runs"][0]["stack"]
    (tmp_path / "campaign-report.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="dataset manifests differ"):
        threesys.build_model(threesys.load(d1), threesys.load(str(tmp_path)))
    assert cli_main(["report", "--three-system", d2, d1, "--out", str(tmp_path / "o")]) == 2
    assert not (tmp_path / "o").exists()


def test_the_command_line_builds_the_report(three_sys, tmp_path):
    d1, d2 = (str(three_sys["dirs"][g]) for g in ("XS", "XS-GEN"))
    assert cli_main(["report", "--three-system", d1, d2, "--out", str(tmp_path)]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["check.json", "concise.html", "index.html",
                                                          "report-3sys.json"]
    assert three.PAIRS == (("opt", "ch"), ("gen", "ch"), ("gen", "opt"))


def test_a_planted_model_error_stops_the_build(three_sys, tmp_path, monkeypatch):
    orig = threesys.build_model

    def wrong(R1, R2):
        M = orig(R1, R2)
        M = copy.deepcopy(M)
        M["gm95"]["gen"] *= 1.5
        return M
    monkeypatch.setattr(threesys, "build_model", wrong)
    logs = []
    rc = threesys.write(str(three_sys["dirs"]["XS"]), str(three_sys["dirs"]["XS-GEN"]), str(tmp_path / "o"),
                        log=logs.append)
    assert rc == 2 and not (tmp_path / "o").exists() and any("DIFF" in x for x in logs)


def test_axis_labels_stay_inside_the_plot():
    P = threesys_page
    for xx, lab in ((P.X0, "10 ms"), (P.X1, "100 s"), (1.5, "1/20\u00d7"), (P.W_DOT, "20\u00d7"), (165.5, "1 s")):
        cx = float(re.search(r'x="([\d.]+)"', P.tick_label(xx, lab)).group(1))
        half = len(lab) * P.CHAR_W / 2
        assert cx - half >= 1 and cx + half <= P.W_DOT - 1 and (">%s<" % lab) in P.tick_label(xx, lab)
    axis = P.Page._axis_svg(P.Page.__new__(P.Page), 10.0, 100000.0)
    assert re.findall(r">([^<]+)</text>", axis) == ["10 ms", "100 ms", "1 s", "10 s", "100 s"]


# ------------------------------------------------------------------ D-429: the engine hook (campreport)

class _Eng:
    def __init__(self, home):
        import types
        self.home = home
        self.spec = types.SimpleNamespace(name="camp", jobs=[])
        self.state, self.events, self.logs, self.saved = {}, [], [], 0

    def event(self, job, kind, text, level="info"):
        self.events.append((kind, text, level))

    def log(self, m):
        self.logs.append(m)

    def save(self, upload=False):
        self.saved += 1


def _engine(tmp_path, three_sys, monkeypatch, gs, ready=None):
    import shutil
    from obench.campaign import campreport
    eng = _Eng(tmp_path / "home")
    www = eng.home / "www" / "reports"
    www.mkdir(parents=True)
    dirs = {}
    for g in gs:
        src = three_sys["dirs"]["XS-GEN" if g.endswith("-GEN") else "XS"]
        dirs[g] = "camp-" + g
        shutil.copytree(src, www / dirs[g])
    ready = set(gs) if ready is None else set(ready)
    monkeypatch.setattr(campreport, "groups", lambda e: list(gs) or [None])
    monkeypatch.setattr(campreport, "get_rp", lambda e, g=None: {"state": "ready" if g in ready else "building",
                                                                  "dir": dirs.get(g)})
    return eng, www, campreport


def test_engine_builds_the_three_system_report_once_both_groups_are_ready(tmp_path, three_sys, monkeypatch):
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN"], ready=["XS"])
    assert cr.build_threesys(eng) == [] and not (www / "camp-XS-3SYS").exists()      # G-GEN still building
    eng2, www, cr = _engine(tmp_path / "b", three_sys, monkeypatch, ["XS", "XS-GEN"])
    recs = cr.build_threesys(eng2)
    assert [r["state"] for r in recs] == ["ready"] and eng2.state["campaign_threesys"]["XS"] is recs[0]
    assert recs[0]["inputs"] == ["camp-XS", "camp-XS-GEN"] and recs[0]["dir"] == "camp-XS-3SYS"
    d = www / "camp-XS-3SYS"
    assert sorted(p.name for p in d.iterdir()) == ["check.json", "concise.html", "index.html", "report-3sys.json"]
    assert json.loads((d / "check.json").read_text())["differences"] == 0
    assert [k for k, *_ in eng2.events] == ["threesys_ready"] and eng2.saved == 1
    assert not (eng2.home / "campaign-report" / "camp-XS-3SYS").exists()
    # built again only when an input is newer than the installed report
    assert cr.build_threesys(eng2) == [] and len(eng2.events) == 1
    import os
    import time
    t = time.time() + 5
    os.utime(www / "camp-XS-GEN" / "campaign-report.json", (t, t))
    assert [r["state"] for r in cr.build_threesys(eng2)] == ["ready"] and len(eng2.events) == 2


def test_engine_without_gen_groups_does_nothing(tmp_path, three_sys, monkeypatch):
    for gs in (["XS", "S-A"], []):
        eng, www, cr = _engine(tmp_path / ("x%d" % len(gs)), three_sys, monkeypatch, gs)
        assert cr.build_threesys(eng) == []
        assert eng.state == {} and eng.events == [] and eng.logs == [] and eng.saved == 0
        assert not any(p.name.endswith("-3SYS") for p in www.iterdir())


def test_engine_logs_an_unpaired_group_once_and_writes_nothing(tmp_path, three_sys, monkeypatch):
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN", "S-A", "M-GEN"])
    recs = cr.build_threesys(eng)
    assert [r["dir"] for r in recs] == ["camp-XS-3SYS"]
    st = eng.state["campaign_threesys"]
    assert st["S-A"]["state"] == st["M-GEN"]["state"] == "unpaired"
    n = len(eng.logs)
    cr.build_threesys(eng)
    assert len(eng.logs) == n and not (www / "camp-S-A-3SYS").exists() and not (www / "camp-M-3SYS").exists()


def test_engine_failure_is_isolated_and_not_retried_on_the_same_inputs(tmp_path, three_sys, monkeypatch):
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN", "S", "S-GEN"])
    # S and S-GEN hold the pair the wrong way round: the build refuses it; XS is still built
    import shutil
    for a, b in (("camp-S", "camp-S-GEN"),):
        shutil.move(str(www / a), str(www / "tmp"))
        shutil.move(str(www / b), str(www / a))
        shutil.move(str(www / "tmp"), str(www / b))
    recs = {r["dir"]: r for r in cr.build_threesys(eng)}
    assert recs["camp-XS-3SYS"]["state"] == "ready" and recs["camp-S-3SYS"]["state"] == "failed"
    assert "not OPTIMIZED" in recs["camp-S-3SYS"]["error"] and not (www / "camp-S-3SYS").exists()
    assert not (eng.home / "campaign-report" / "camp-S-3SYS").exists()
    assert sorted(k for k, *_ in eng.events) == ["threesys_failed", "threesys_ready"]
    assert cr.build_threesys(eng) == []                                     # same inputs: not tried again
    # an error inside the build is recorded too, and nothing is raised
    monkeypatch.setattr(threesys, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    import os
    import time
    t = time.time() + 5
    os.utime(www / "camp-XS" / "campaign-report.json", (t, t))
    recs = cr.build_threesys(eng)
    assert [r["state"] for r in recs] == ["failed"] and "disk full" in recs[0]["error"]
    assert (www / "camp-XS-3SYS" / "concise.html").is_file()                 # the installed report is kept


def test_report_step_builds_the_three_system_report_before_the_summary(monkeypatch, tmp_path):
    from obench.campaign import campreport
    calls = []
    monkeypatch.setattr(campreport, "build_threesys", lambda e: calls.append("3sys"))
    monkeypatch.setattr(campreport, "build_summary", lambda e: calls.append("summary"))
    eng = _Eng(tmp_path)
    work = tmp_path / "w"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({"state": "ready", "ended": "2026-12-01T00:00:00Z"}))
    campreport.step(eng, {"work": str(work), "started": "2026-12-01T00:00:00Z", "dir": "camp-XS", "pid": None})
    assert calls == ["3sys", "summary"]


def test_the_publisher_publishes_a_three_system_report_beside_the_merged_reports(tmp_path, three_sys):
    import shutil
    from obench.mc import publish as P
    from test_reports import home
    b, h = home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    shutil.copytree(three_sys["out"], h / "www" / "reports" / "c1-XS-3SYS")
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    camp = {"campaign": "c1", "jobs": []}
    assert pub.publish_merged_reports(camp, st) == []
    out = tmp_path / "out" / "reports"
    assert (out / "merged-c1-XS-3SYS.html").is_file() and (out / "merged-c1-XS-3SYS--concise.html").is_file()
    assert json.loads((out / "merged-c1-XS-3SYS.json").read_text())["kind"] == "three-system-round"
    assert 'href="merged-c1-XS-3SYS.html' in (out / "merged-c1-XS-3SYS--concise.html").read_text()
    ent = camp["merged_reports"][0]
    assert ent["dir"] == "c1-XS-3SYS" and ent["concise"].endswith("merged-c1-XS-3SYS--concise.html")
    assert P.Publisher.report_rank("c1", "c1-XS-3SYS", ["XS", "XS-GEN"]) == 0     # never the primary report


def test_d430_a_partial_report_of_either_group_builds_nothing(tmp_path, three_sys, monkeypatch):
    import shutil
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN"])
    shutil.copytree(www / "camp-XS-GEN", www / "camp-XS-GEN-partial")
    monkeypatch.setattr(cr, "get_rp", lambda e, g=None: {"state": "ready",
                                                         "dir": "camp-XS-GEN-partial" if g == "XS-GEN" else "camp-XS"})
    assert cr.build_threesys(eng) == [] and not eng.events and not (www / "camp-XS-3SYS").exists()


def test_d430_the_summary_leaves_out_an_input_without_a_scored_query(tmp_path):
    from obench.report import summary
    import test_publishing
    r = tmp_path / "in"
    a = test_publishing.make_report(r, "camp", "XS", "XS", "W1", "xs-r", 1.0, 1)
    b = test_publishing.make_report(r, "camp", "S-A-GEN-partial", "S", "W1", "sag-r", 1.2, 2)
    f = b / "campaign-report.json"
    doc = json.loads(f.read_text())
    for x in doc["runs"]:
        x["overall"] = {}
    (doc.get("merged") or {})["overall"] = {}
    f.write_text(json.dumps(doc))
    out, lines = tmp_path / "out", []
    assert summary.write([str(a), str(b)], str(out), log=lines.append) == 0
    man = json.loads((out / "summary.json").read_text())
    assert [x["input"] for x in man["left_out"]] == [str(b)] and man["check"]["differences"] == 0
    assert [x["label"] for x in man["runs"]] == ["XS"]
    assert "Left out of this page until they have a scored query: camp-S-A-GEN-partial (S-A-GEN-partial)." in (
        out / "summary.html").read_text()
    assert any("left out" in x for x in lines)


# ------------------------------------------------------------------ round 3: D-431 to D-434

def _pages(t):
    return {"concise": (t["out"] / "concise.html").read_text(), "full": (t["out"] / "index.html").read_text()}


def test_every_query_opens_a_detail_view_without_script(three_sys):
    M = _M(three_sys)
    for name, page in _pages(three_sys).items():
        assert "<script" not in page.lower()
        assert ".qd{display:none}.qd:target{display:block" in page.replace("\n", "")
        for q in M["order"]:
            assert page.count('<section class="qd" id="q-%s"' % q) == 1
            assert 'href="#q-%s"' % q in page
        # the latency table links each query and the close link goes back to it
        assert page.count('href="#latency">&times; Close') == len(M["order"])


def test_detail_view_holds_statistics_answers_and_raw_links(three_sys):
    import numpy as np
    from obench.report import threesys_detail as D
    M = _M(three_sys)
    xs = M["queries"]["Q3"]["ms"]["gen"]
    st = D.qstats(xs)
    for p in (10, 50, 90, 95, 99):
        assert st["p%d" % p] == pytest.approx(float(np.percentile(xs, p)), rel=1e-12)
    assert st["sd"] == pytest.approx(float(np.std(xs)), rel=1e-12)
    page = _pages(three_sys)["concise"]
    sec = page[page.index('id="q-Q2"'):page.index('id="q-Q3"')]
    assert "source = logs | where x = 0 | head 10" in sec and "SELECT * FROM logs WHERE x = 0 LIMIT 10" in sec
    assert "<b>mismatch</b>" in sec and "row 0 differs" in sec and "<code>=!</code>" in sec
    assert 'href="../camp-xs-gen/raw-Q2.html"' in sec
    assert 'data-k="c|d|Q2|an|2|1|os|rows" data-v="11"' in sec
    assert 'data-k="c|d|Q2|an|2|1|differ" data-v="3"' in sec
    # Q4 failed on OS-GEN: no lane of executions, and the reason is given
    sec4 = page[page.index('id="q-Q4"'):page.index('id="q-Q5"')]
    assert "a scored execution failed" in sec4 and "not scored on OS-GEN (job 2)" in sec4


def test_lanes_have_tooltips_the_check_reads_back(three_sys):
    pages = _pages(three_sys)
    tips = threesyscheck.TIP.findall(pages["concise"])
    assert any(k.startswith("c|mk|Q1|") for k, _ in tips) and any(k.startswith("c|dp|Q1|gen|") for k, _ in tips)
    k, text = [x for x in tips if x[0] == "c|mk|Q1|opt"][0]
    assert text.startswith("OS-OPT: p10 ") and text.endswith(", n 12")
    f1 = str(three_sys["dirs"]["XS"] / "campaign-report.json")
    f2 = str(three_sys["dirs"]["XS-GEN"] / "campaign-report.json")
    bad = dict(pages, concise=pages["concise"].replace("<title>%s</title>" % text, "<title>%s</title>" % text.replace(
        "p10 ", "p10 9")))
    res = threesyscheck.check(bad, f1, f2)
    assert [d["key"] for d in res["diffs"]] == ["c|mk|Q1|opt"]
    bad = dict(pages, full=re.sub(r'(data-k="f\|d\|Q3\|st\|gen\|p95" data-v=")[^"]*', r"\g<1>1.0", pages["full"]))
    assert [d["key"] for d in threesyscheck.check(bad, f1, f2)["diffs"]] == ["f|d|Q3|st|gen|p95"]


def test_appendix_shows_schema_files_by_their_hash_and_withholds_secrets(three_sys):
    M = _M(three_sys)
    st = {f["path"]: f["status"] for f in M["appendix"]["schema_files"]}
    assert st == {SCHEMA: "match", "clickhouse/clickstack/otel_traces.sql": "differs"}
    for page in _pages(three_sys).values():
        a = page[page.index('<h2 id="appendix">'):page.index('<section class="qd"')]
        assert "the code tree&#x27;s file has the run&#x27;s sha256" in a and "not shown" in a
        assert "CREATE TABLE" in a                             # the matching file is shown in full
        assert "s3cr3t-value" not in page and "withheld" in a
        assert "OS-OPT" in a and "OS-GEN" in a and "ClickHouse" in a


def test_a_code_change_rebuilds_the_three_system_report(tmp_path, three_sys, monkeypatch):
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN"])
    assert [r["state"] for r in cr.build_threesys(eng)] == ["ready"]
    assert json.loads((www / "camp-XS-3SYS" / "report-3sys.json").read_text())["builder"] == \
        threesys.builder_version() == eng.state["campaign_threesys"]["XS"]["builder"]
    assert cr.build_threesys(eng) == []                                     # same code, same inputs
    monkeypatch.setattr(threesys, "builder_version", lambda: "f" * 64)
    assert [r["state"] for r in cr.build_threesys(eng)] == ["ready"]         # other code: built again
    assert json.loads((www / "camp-XS-3SYS" / "report-3sys.json").read_text())["builder"] == "f" * 64


def test_d450_a_poll_with_nothing_due_rebuilds_on_a_builder_change(tmp_path, three_sys, monkeypatch):
    eng, www, cr = _engine(tmp_path, three_sys, monkeypatch, ["XS", "XS-GEN"])
    assert [r["state"] for r in cr.build_threesys(eng)] == ["ready"]
    monkeypatch.setattr(cr, "due", lambda eng, g: None)                    # every merged report is current
    monkeypatch.setattr(threesys, "builder_version", lambda: "e" * 64)
    cr.poll(eng)
    assert json.loads((www / "camp-XS-3SYS" / "report-3sys.json").read_text())["builder"] == "e" * 64
    assert eng.state["campaign_threesys"]["XS"]["builder"] == "e" * 64


def test_the_publisher_relinks_job_raw_pages_of_three_system_reports_only():
    from obench.mc.publish import Publisher as P
    txt = '<a href="../p1-os39-gen1-XS/raw-Q38.html">x</a> <a href="raw-Q1.html">y</a>'
    assert P.sibling_relink(txt, "p1-os39-gen1-XS-3SYS") == (
        '<a href="merged-p1-os39-gen1-XS--raw-Q38.html">x</a> <a href="raw-Q1.html">y</a>')
    assert P.sibling_relink(txt, "p1-os39-gen1-XS") == txt


# ------------------------------------------------------------------ round 4: D-435, D-436

def test_the_row_chart_has_room_a_key_and_the_scale_on_every_level_row(three_sys):
    page = _pages(three_sys)["concise"]
    lat = page[page.index('<h2 id="latency">'):page.index('<h2 id="sets">')]
    assert '<table class="lat">' in lat and '<col style="width:396px">' in lat
    assert lat.count('<svg viewBox="0 0 392 44" width="392" height="44"') == len(_M(three_sys)["order"])
    assert lat.count('class="trk"') >= 3 * len(_M(three_sys)["order"])
    key = lat[:lat.index("</div>")]
    for part in (">p10<", ">p50<", ">p90<", ">p99<", "failed or timed out"):
        assert part in key
    grp = re.findall(r'<tr class="grp"><td>[^<]*</td><td class="lanes"><svg[^>]*>(.*?)</svg>', lat)
    assert grp and all("ms</text>" in g for g in grp)                   # the axis again on each level row


def test_failed_executions_are_drawn_at_the_timeout(three_sys):
    pages = _pages(three_sys)
    want = "OS-GEN: 2 of 14 timed executions failed (timeout 2); no answer within 60 s (client read timeout)"
    for pfx, page in (("c", pages["concise"]), ("f", pages["full"])):
        tips = dict(threesyscheck.TIP.findall(page))
        assert tips["%s|fl|Q4|gen" % pfx] == want and tips["%s|fz|Q4|gen" % pfx] == want
        assert "2 timeouts (60 s)" in page and 'class="cz cz-gen"' in page
    f1 = str(three_sys["dirs"]["XS"] / "campaign-report.json")
    f2 = str(three_sys["dirs"]["XS-GEN"] / "campaign-report.json")
    cut = re.sub(r'<g class="ln" data-t="c\|fl\|Q4\|gen">.*?</g>', "", pages["concise"], flags=re.S)
    assert cut != pages["concise"]
    assert [d["key"] for d in threesyscheck.check(dict(pages, concise=cut), f1, f2)["diffs"]] == ["c|fl|Q4|gen"]


def test_the_detail_view_has_an_ecdf_panel(three_sys):
    page = _pages(three_sys)["concise"]
    sec = page[page.index('id="q-Q4"'):page.index('id="q-Q5"')]
    assert "cumulative distribution" in sec
    for s in ("ch", "opt", "gen"):
        assert 'class="ec tk-%s"' % s in sec
    assert 'class="ec tk-ch ec-ch2"' in sec and "OS-GEN has failed executions" in sec


def test_d437_a_reruns_load_setting_override_is_named_in_both_views(three_sys, tmp_path):
    import shutil
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    f = b / "campaign-report.json"
    doc = json.loads(f.read_text())
    doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["1"]["loader_override"] = {"os_bulk_resend_cap": 1000}
    f.write_text(json.dumps(doc))
    assert threesys.write(str(a), str(b), str(tmp_path / "out"), log=lambda s: None) == 0
    for name in ("concise.html", "index.html"):
        import html as H
        t = H.unescape(re.sub(r"<[^>]+>", "", (tmp_path / "out" / name).read_text())).replace("\xa0", " ")
        assert "Load settings changed for a rerun (D-437): \u25b2 OS-GEN, round 1: OpenSearch bulk re-send cap per " \
               "client 1000" in t, name


# ------------------------------------------------------------------ round 5: P95 shown, medians decide (D-441)

def test_stats_p95_and_its_bootstrap_follow_the_median_rules():
    import numpy as np
    from obench import stats
    xs = [12.13, 11.69, 11.19, 11.68, 12.04, 11.92, 12.06, 12.57, 12.16, 11.89, 11.8, 11.15, 11.04, 11.67, 10.76, 11.52,
          11.99, 11.81, 11.95, 12.62]
    assert stats.p95(xs) == pytest.approx(float(np.percentile(xs, 95)), rel=1e-12)
    assert stats.p95([3.0, 1.0, 2.0, 4.0, 5.0]) == pytest.approx(4.8)        # k = (5 - 1) * 0.95 = 3.8
    # the same draws: the bootstrap 50th percentile is the bootstrap median, the medians are unchanged
    a = stats.boot_medians([xs, xs[:7]], 500, np.random.default_rng(3))
    b = stats.boot_quantile([xs, xs[:7]], 50, 500, np.random.default_rng(3))
    assert np.allclose(a, b)
    c = stats.boot_quantile([xs], 95, 500, np.random.default_rng(3))
    d = np.nanpercentile(stats._boot_draws([xs], 500, np.random.default_rng(3)), 95, axis=1)
    assert np.allclose(c, d)


def test_shown_numbers_are_p95_and_verdicts_stay_on_medians(three_sys):
    import numpy as np
    from obench import stats
    M = _M(three_sys)
    pages = _pages(three_sys)
    for page in pages.values():
        assert "Numbers shown are P95" in page and "decided on medians (D-441)" in page
    for q in M["pairs"]["gen_opt"]["queries"]:
        x = M["queries"][q]
        assert x["p95"]["gen"] == pytest.approx(float(np.percentile(x["ms"]["gen"], 95)), rel=1e-12)
        c = x["cmp"]["gen_opt"]
        rng = np.random.default_rng(threesys.p95_seed("gen_opt", M["runs"]["gen"], q))
        r = stats.boot_quantile([x["ms"]["gen"]], 95, 10000, rng) / stats.boot_quantile([x["ms"]["opt"]], 95, 10000, rng)
        assert c["p95"]["ratio"] == pytest.approx(x["p95"]["gen"] / x["p95"]["opt"], rel=1e-12)
        assert (c["p95"]["lo"], c["p95"]["hi"]) == (float(np.percentile(r, 2.5)), float(np.percentile(r, 97.5)))
        # the shown cell is the P95 with its count (12 timed executions here), the verdict the median one
        assert ('data-k="c|q|%s|p95|gen" data-v="%r"' % (q, x["p95"]["gen"])) in pages["concise"]
        assert ('data-k="c|q|%s|p95|gen|n" data-v="12">n=12' % q) in pages["concise"]
        assert ('data-k="c|q|%s|gen_opt|v" data-v="%s"' % (q, c["faster"])) in pages["concise"]
    # the stored scoring is unchanged: medians and their verdicts as in report G and G-GEN
    for k, g in (("opt_ch", "XS"), ("gen_ch", "XS-GEN")):
        r0 = json.loads((three_sys["dirs"][g] / "campaign-report.json").read_text())["runs"][0]
        assert M["pairs"][k]["geo"] == r0["overall"]["geomean"]
    g = M["pairs"]["gen_opt"]["queries"]
    assert M["pairs"]["gen_opt"]["p95"]["geo"] == pytest.approx(
        float(np.exp(np.mean([np.log(M["queries"][q]["cmp"]["gen_opt"]["p95"]["ratio"]) for q in g]))), rel=1e-12)
    assert 'data-k="c|gm|gen"' in pages["concise"] and M["gm95"]["gen"] > 0


def test_d446_bulk_size_index_settings_and_append_only_in_both_views(three_sys, tmp_path):
    import shutil
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    f = b / "campaign-report.json"
    doc = json.loads(f.read_text())
    doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["1"]["loader_override"] = {
        "os_bulk_mb": 16, "os_index_settings": {"index.append_only.enabled": "true",
                                                "index.translog.batch_append.max_size": "16mb"}}
    doc["tests"]["per_test"].setdefault("TC-STO-01", {})["append_only"] = [["os", 1]]
    f.write_text(json.dumps(doc))
    assert threesys.write(str(a), str(b), str(tmp_path / "out"), log=lambda s: None) == 0
    import html as H
    for name in ("concise.html", "index.html"):
        t = H.unescape(re.sub(r"<[^>]+>", "", (tmp_path / "out" / name).read_text())).replace("\xa0", " ")
        assert "Load settings changed for a rerun (D-437): \u25b2 OS-GEN, round 1: OpenSearch bulk size 16 MB " \
               "(instead of the job's); index settings added to every index the load created: " \
               "index.append_only.enabled = true, index.translog.batch_append.max_size = 16mb" in t, name
        assert "Append-only indices (D-446): \u25b2 OS-GEN, round 1 ran with index.append_only.enabled true" in t, name


def test_d448_a_request_the_load_did_not_receive_is_named_as_not_applied(three_sys, tmp_path):
    import shutil
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    f = b / "campaign-report.json"
    doc = json.loads(f.read_text())
    doc["tests"]["per_test"]["TC-ING-01"]["os"]["rounds"]["1"]["loader_override_not_applied"] = {
        "requested": {"os_bulk_resend_cap": 1000}, "applied": {}, "not_applied": {"os_bulk_resend_cap": 1000},
        "reason": "not_passed", "clients": {"cli-a": {"requests": 185166, "resent": 0, "d176_cap": 50},
                                            "cli-b": {"requests": 184900, "resent": 3, "d176_cap": 50}}}
    f.write_text(json.dumps(doc))
    assert threesys.write(str(a), str(b), str(tmp_path / "out"), log=lambda s: None) == 0
    import html as H
    for name in ("concise.html", "index.html"):
        t = H.unescape(re.sub(r"<[^>]+>", "", (tmp_path / "out" / name).read_text())).replace("\xa0", " ")
        assert "Load settings requested for a rerun but not applied (D-448): \u25b2 OS-GEN, round 1: OpenSearch " \
               "bulk re-send cap per client 1000 (instead of D-176's min(50, max(10, bulks sent / 100))) was " \
               "requested and not applied: the loader code of that attempt did not pass it to the clients (D-447). " \
               "The load ran with the D-176 re-send rule" in t, name
        assert "client cli-a: 0 whole-bulk re-sends of 185,166 bulk requests (D-176 cap at that count: 50); client " \
               "cli-b: 3 whole-bulk re-sends of 184,900 bulk requests" in t, name
        assert "Load settings changed for a rerun (D-437)" not in t, name


# ------------------------------------------------------------------ D-442: the two-system pages show P95

def test_d442_two_system_concise_shows_p95_and_the_check_reproduces_it(three_sys):
    import numpy as np
    from obench.report import concise, p95two, twosyscheck
    rng = np.random.default_rng(7)
    ex = {q: {s: [float(round(x, 3)) for x in rng.lognormal(np.log(m), 0.3, n)] for s, m in (("os", a), ("ch", b))}
          for q, a, b, n in (("Q1", 20.0, 10.0, 20), ("Q2", 50.0, 60.0, 5), ("Q3", 8.0, 4.0, 20))}
    mq = {q: {"geomean": float(np.median(v["os"]) / np.median(v["ch"])), "per_stack": [None], "n": 1, "common": True,
              "os_ms": float(np.median(v["os"])), "ch_ms": float(np.median(v["ch"])),
              "per_stack_os_ms": [float(np.median(v["os"]))], "per_stack_ch_ms": [float(np.median(v["ch"]))],
              "readings": ["lower latency: ch"]} for q, v in ex.items()}
    doc = {"runs": [{"run_id": "r1", "rounds": [1]}],
           "merged": {"queries": mq, "common": {"ids": sorted(ex)}, "overall": {"geomean": 1.5, "n": 3, "per_stack": [1.5]},
                      "categories": {}},
           "tests": {"per_test": {"TC-SER-01": {q: {s: {"rounds": {"1": {"ms": v[s]}}} for s in v} for q, v in ex.items()}}}}
    P0 = p95two.block(doc)
    qs = concise.query_rows(doc, {}, None, P0)
    page = concise.kpis(doc, qs, [], P0) + concise.latency_html(doc, qs, P0) + concise.queries_html(qs, set(), doc)
    res = twosyscheck.check({"concise": page}, doc)
    assert res["values"] > 0 and res["differences"] == 0, res["diffs"]
    assert concise.P95_NOTE in page and "OS-OPT P95 ms" in page
    P = p95two.block(doc)
    ser = doc["tests"]["per_test"]["TC-SER-01"]
    q = next(q for q in P["overall"]["ids"])
    ms = ser[q]["os"]["rounds"][str(doc["runs"][0]["rounds"][0])]["ms"]
    assert P["q"][q]["os"] == pytest.approx(float(np.percentile(ms, 95)), rel=1e-12)
    assert 'data-k="t|q|Q2|p95|os|n" data-v="5">n=5' in page           # fewer than 20 executions: the count
    assert doc["merged"]["overall"]["geomean"] == 1.5                     # the stored score is untouched
    k = 'data-k="t|q|%s|r95" data-v="' % q
    i = page.index(k) + len(k)
    j = page.index('"', i)
    bad = page[:i] + repr(float(page[i:j]) * 1.01) + page[j:]
    assert {d["key"] for d in twosyscheck.check({"concise": bad}, doc)["diffs"]} == {"t|q|%s|r95" % q}
