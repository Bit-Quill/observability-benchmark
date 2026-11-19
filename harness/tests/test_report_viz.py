# SPDX-License-Identifier: Apache-2.0
"""The charts of the merged campaign report draw exactly the numbers of its tables and of the source records, on
synthetic run folders: every mark's data-v / data-x is compared with campaign-report.json (the dict the tables are
written from) and with the unit's result.json."""
import json
import re

from obench.report import charts as C
from obench.report import viz

MARK = re.compile(r'<(?:circle|rect|path|line|td)\b[^>]*?data-c="([^"]*)" data-k="([^"]*)" data-v="([^"]*)"'
                  r'(?: data-x="([^"]*)")?')


def unit(run, name, res, status="done", typ="serial"):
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
        unit(run, "r%d-TC-SER-01-%s" % (rnd, s), {"queries": {"A1": {"errors": 0, "summary": summ(10.0 * f * k)},
                                                               "QA1": {"errors": 0, "summary": summ(3.0 * f * k)}}})
        unit(run, "r%d-TC-SER-02-%s" % (rnd, s), {"queries": {"A1": {"ms": 40.0 * f * k, "status": "ok"}}},
             typ="first_run")
        unit(run, "r%d-TC-ING-01-%s" % (rnd, s), {"rows": 5000, "seconds": 10.0, "rows_per_s": 500.0 * f * k,
                                                   "identity": {"t": True}, "targets": {"t": {"rows": 5000}}},
             typ="ingest")
        unit(run, "r%d-TC-STO-01-%s" % (rnd, s), {"targets": {"t": {"bytes": int(3e9 * f), "bytes_per_row": 30.0 * f,
                                                                    "ratio_vs_parquet": 1.5}}}, typ="storage")
        unit(run, "r%d-TC-CON-01-%s" % (rnd, s), sweep_res(10.0 * k / f, 1000.0), typ="sweep",
             status="invalid" if s == "os" and rnd == 2 else "done")
        unit(run, "r%d-TC-CON-04-%s" % (rnd, s), sweep_res(5.0 * k / f, 5000.0, {"knee_p99_ms": 5000.0,
                                                                                 "mix_p99_ms": 2000.0}), typ="sweep")
        unit(run, "r%d-SAT-PROBE-%s" % (rnd, s), dict(sweep_res(20.0 * k / f, 500.0), query="A1"),
             typ="saturation_probe")
        unit(run, "r%d-TC-DSH-01-%s" % (rnd, s), {"target_p99_ms": 2000.0, "max_users_at_target": 50, "steps": [
            {"step": "u%d" % n, "users": n, "p99_ms": 100.0 * n * f * k, "p50_ms": 50.0} for n in (10, 50, 100)]},
            typ="dashboard")
        unit(run, "r%d-TC-ALR-01-%s" % (rnd, s), {"target_p99_ms": 2000.0, "steps": [
            {"step": "n%d" % n, "rules": n, "p99_ms": 0.5 * n * f} for n in (250, 1000)]}, typ="alerts")
        unit(run, "r%d-TC-ISO-01-%s" % (rnd, s), {"cases": [{"step": "heavy%d" % n, "streams": n,
                                                             "p99_ms": 100.0 + 40.0 * n * f} for n in (0, 1, 4)]},
             typ="isolation")
        unit(run, "r%d-TC-WIN-01-%s" % (rnd, s), {"queries": {"A1": {w: {"summary": {"p50": 10.0 * (i + 1) * f}}
                                                                    for i, w in enumerate(viz.WINDOWS)}}},
             typ="window")
        unit(run, "r%d-TC-FRS-01-%s" % (rnd, s), {"lag_s": {"p50": 2.0 * f, "p90": 3.0 * f, "p99": 4.0 * f,
                                                            "max": 5.0 * f, "n": 40}, "lost": 0, "markers": 40},
             typ="freshness")
        unit(run, "r%d-TC-MIX-01-%s" % (rnd, s), {"step": {"p99_ms": 700.0 * f}, "reference_step": {"p99_ms": 500.0 * f}},
             typ="under_ingest")
    tp = run.parent / (rid + "-tp")
    mm = run.parent / (rid + "-mm10")
    for s, f in (("os", 2.0), ("ch", 1.0)):
        unit(tp, "r%d-TC-CON-05-%s" % (rnd, s), {"levels": {
            "25": {"reading": {"max_rate_at_slo": 3.0 / f}, "ingest_rows_s": 100.0},
            "50": {"reading": {"max_rate_at_slo": 1.0 / f}, "ingest_rows_s": 200.0}}}, typ="sweep_ingest")
        unit(mm, "r%d-TC-HOLD-01S-%s" % (rnd, s), {"holds": {"TC-CON-03S": {
            "slo_p99_ms": 10000.0, "knee_rps": 4.0, "label": "max sustained rate 4.0 req/s", "steps": [
                {"step": "h0", "offered_rps": 4.0, "windows": [{"window": i, "requests": 100, "p99_ms": 900.0 + i * f,
                                                               "error_rate": 0.0} for i in range(4)]}]}}},
             typ="hold")
        unit(mm, "r%d-TC-PEAK-01S-%s" % (rnd, s), {"peaks": {"TC-CON-03S": {
            "slo_p99_ms": 100000.0, "start_from": "first saturated step", "stop": "errors > 1%",
            "peak": {"achieved_rps": 7.5 / f}, "steps": [
                {"step": "p%d" % i, "offered_rps": 5.0 + i, "achieved_rps": (5.0 + i * 0.5) / f, "p99_ms": 2000.0,
                 "error_rate": 0.0} for i in range(3)]}}}, typ="peak")
    return run, tp, mm


def marks(html):
    out = {}
    for c, k, v, x in MARK.findall(html):
        out[k] = (v, x)
    return out


def r4(v):
    return C.dv(v)


def test_every_chart_point_equals_the_table_data_and_the_source(tmp_path):
    from obench.report.campaign import build_campaign
    a = main_run(tmp_path, "rs-a1", 1, 1.0)
    b = main_run(tmp_path, "rs-b1", 2, 1.5)
    out = tmp_path / "out"
    build_campaign([str(a[0]), str(b[0])], str(out), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    html = (out / "index.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    pt = doc["tests"]["per_test"]
    m = marks(html)
    src = lambda run, u: json.loads((run / u / "a1" / "result.json").read_text())  # noqa: E731
    n = 0
    # TC-SER-01: p50 / p90 / p99 per query, system and round = table data = result.json
    for (run, rnd) in ((a[0], 1), (b[0], 2)):
        for s in ("os", "ch"):
            res = src(run, "r%d-TC-SER-01-%s" % (rnd, s))
            for q in ("A1", "QA1"):
                for p in ("p50", "p90", "p99"):
                    want = res["queries"][q]["summary"][p]
                    assert pt["TC-SER-01"][q][s]["rounds"][str(rnd)][p] == round(want, 4)
                    assert m["TC-SER-01/%s/%d/%s/%s" % (s, rnd, q, p)][0] == r4(want)
                    n += 1
            assert m["TC-SER-02/%s/%d/A1/p50" % (s, rnd)][0] == r4(src(run, "r%d-TC-SER-02-%s" % (rnd, s))[
                "queries"]["A1"]["ms"])
            # ingest and storage bars
            assert m["TC-ING-01/%s/%d/rows_per_s" % (s, rnd)][0] == r4(pt["TC-ING-01"][s]["rounds"][str(rnd)][
                "rows_per_s"]) == r4(src(run, "r%d-TC-ING-01-%s" % (rnd, s))["rows_per_s"])
            sto = src(run, "r%d-TC-STO-01-%s" % (rnd, s))["targets"]["t"]
            assert m["TC-STO-01/%s/%d/t/gb" % (s, rnd)][0] == r4(sto["bytes"] / 1e9) == r4(
                pt["TC-STO-01"]["%s/t" % s]["rounds"][str(rnd)]["gb"])
            assert m["TC-STO-01/%s/%d/t/bytes_per_row" % (s, rnd)][0] == r4(sto["bytes_per_row"])
            # sweeps: every step sample (the repeat too) at (offered, p99); the knee = the table's knee
            for tid in ("TC-CON-01", "TC-CON-04", "SAT-PROBE"):
                res = src(run, "r%d-%s-%s" % (rnd, tid, s))
                for i, st in enumerate(res["steps"]):
                    assert m["%s/%s/%d/%d" % (tid, s, rnd, i)] == (r4(st["p99_ms"]), r4(st["offered_rps"]))
                    n += 1
                if tid == "SAT-PROBE":
                    assert pt[tid][s]["rounds"][str(rnd)]["max_rate_at_slo"] == round(res["reading"]["max_rate_at_slo"], 4)
                    continue
                knee = pt["sweeps"][tid][s][str(rnd)]["knee_rps"]
                assert knee == round(res["reading"]["max_rate_at_slo"], 4)
                assert m["vline/%s/knee" % s] and ('data-k="vline/%s/knee" data-v="%s"' % (s, r4(knee))) in html
            # step tests: chart points = the JSON points = result.json
            dsh = src(run, "r%d-TC-DSH-01-%s" % (rnd, s))["steps"]
            assert pt["TC-DSH-01"]["points"][s][str(rnd)] == [[x["users"], round(x["p99_ms"], 4)] for x in dsh]
            for x in dsh:
                assert m["TC-DSH-01/%s/%d/%s" % (s, rnd, x["step"])] == (r4(x["p99_ms"]), r4(x["users"]))
                n += 1
            for x in src(run, "r%d-TC-ALR-01-%s" % (rnd, s))["steps"]:
                assert m["TC-ALR-01/%s/%d/%s" % (s, rnd, x["step"])] == (r4(x["p99_ms"]), r4(x["rules"]))
            for x in src(run, "r%d-TC-ISO-01-%s" % (rnd, s))["cases"]:
                assert m["TC-ISO-01/%s/%d/%s" % (s, rnd, x["step"])] == (r4(x["p99_ms"]), r4(x["streams"]))
            win = src(run, "r%d-TC-WIN-01-%s" % (rnd, s))["queries"]["A1"]
            for i, w in enumerate(viz.WINDOWS):
                assert m["TC-WIN-01-A1/%s/%d/%s" % (s, rnd, w)] == (r4(win[w]["summary"]["p50"]), r4(i))
            lag = src(run, "r%d-TC-FRS-01-%s" % (rnd, s))["lag_s"]
            for p in ("p50", "p90", "p99"):
                assert m["TC-FRS-01/%s/%d/%s" % (s, rnd, p)][0] == r4(lag[p]) == r4(
                    pt["TC-FRS-01"]["points"][s][str(rnd)][p])
            mx = src(run, "r%d-TC-MIX-01-%s" % (rnd, s))
            assert m["TC-MIX-01/%s/%d/under" % (s, rnd)][0] == r4(mx["step"]["p99_ms"])
            assert m["TC-MIX-01/%s/%d/reference" % (s, rnd)][0] == r4(mx["reference_step"]["p99_ms"])
            lv = src(a[1] if rnd == 1 else b[1], "r%d-TC-CON-05-%s" % (rnd, s))["levels"]
            for k in ("25", "50"):
                assert m["TC-CON-05/%s/%d/L%s" % (s, rnd, k)] == (r4(lv[k]["reading"]["max_rate_at_slo"]), r4(float(k)))
            mm = a[2] if rnd == 1 else b[2]
            ho = src(mm, "r%d-TC-HOLD-01S-%s" % (rnd, s))["holds"]["TC-CON-03S"]["steps"][0]["windows"]
            assert pt["TC-HOLD-01S"]["points"][s][str(rnd)]["TC-CON-03S/0"] == [w["p99_ms"] for w in ho]
            for w in ho:
                assert m["TC-HOLD-01S/%s/%d/TC-CON-03S/0/%d" % (s, rnd, w["window"])] == (r4(w["p99_ms"]),
                                                                                         r4(w["window"]))
            for i, st in enumerate(src(mm, "r%d-TC-PEAK-01S-%s" % (rnd, s))["peaks"]["TC-CON-03S"]["steps"]):
                assert m["TC-PEAK-01S/%s/%d/TC-CON-03S/%d" % (s, rnd, i)] == (r4(st["achieved_rps"]),
                                                                             r4(st["offered_rps"]))
    # ratios and categories = the across-stacks tables (campaign-report.json merged)
    mg = doc["merged"]
    for q, v in mg["queries"].items():
        for i, x in enumerate(v["per_stack"]):
            assert m["ratio/%s/r%d" % (q, i + 1)][0] == r4(x)
        assert m["ratio/%s/merged" % q][0] == r4(v["geomean"])
    # D-114: the categories of the common query set (catalog), each round's value over that set
    from obench.report import categories as CATS
    assert list(mg["categories"]) == CATS.ordered(CATS.scores(lambda q: q, mg["common"]["ids"]))
    for su, v in mg["categories"].items():
        assert m["cat/%s/merged" % su][0] == r4(v["geomean"])
        for i, x in enumerate(v["per_stack"]):
            assert m["cat/%s/r%d" % (su, i + 1)][0] == r4(x)
    assert m["cat/all/merged"][0] == r4(mg["overall"]["geomean"])
    # cost = the cost table
    for r, c in doc["tests"]["cost"].items():
        assert m["cost/%s/usd" % r][0] == r4(c["usd"])
        for s in ("os", "ch"):
            if c["queries_per_usd_at_knee"][s] is not None:      # None: the knee's unit did not end as done
                assert m["cost/%s/qpd/%s" % (r, s)][0] == r4(c["queries_per_usd_at_knee"][s])
    # the validity matrix = the gates table: every current unit, its verdict
    for u in doc["tests"]["gates"]["units"]:
        assert m["valid/%s/%s/%s" % (u["test"], u["system"], u["round"])][0] == u["status"]
    assert m["valid/TC-CON-01/os/2"][0] != "done"                    # the invalid unit is not shown as done
    assert n >= 84                                                       # every counted point was checked
    # self-contained and deterministic
    assert re.findall(r"<script\b([^>]*)>", html) == [""] and not re.search(r'(?:src|href)="(?:https?:)?//', html)
    out2 = tmp_path / "out2"
    build_campaign([str(a[0]), str(b[0])], str(out2), name="synthetic", post_paths=[str(a[1]), str(b[1])],
                   secondary_paths=[str(a[2]), str(b[2])])
    # D-139: the banner names the other comparison's directory, which follows the output directory's name
    assert (out2 / "index.html").read_text().replace("out2-clickstack", "out-clickstack") == html


def test_the_matrix_labels_a_re_derived_verdict_with_the_run_time_one():
    units = [{"test": "TC-X-01", "system": "os", "round": 1, "status": "done", "engine_status": "invalid",
              "rederived": {"rules": ["D-87"]}},
             {"test": "TC-X-01", "system": "ch", "round": 1, "status": "invalid"}]
    h = viz.validity(units, ["TC-X-01"], lambda t: t)
    assert 'class="c st-ok rd"' in h and "re-derived (D-87); run time: invalid" in h and 'class="c st-bad"' in h


def test_log_axes_are_labelled_and_values_are_not_clipped():
    svg = C.xy("t", [{"s": "os", "pts": [{"x": 3.0, "y": 0.02, "k": "a"}, {"x": 3000.0, "y": 2.0e5, "k": "b"}]}],
               "t", "offered req/s", "p99 ms", logx=True, logy=True)
    assert "offered req/s (log scale)" in svg and "p99 ms (log scale)" in svg
    sc = C.Scale([0.02, 2.0e5], 0, 100, True)
    assert sc.lo <= 0.02 and sc.hi >= 2.0e5


def test_a_sweep_without_a_knee_reads_no_knee(tmp_path):
    from obench.report import campaign_tests as CT
    u = {"round": 1, "system": "os", "test": "TC-CON-03", "status": "invalid", "dir": str(tmp_path),
         "result": {"slo_p99_ms": 2000.0, "reading": {"max_rate_at_slo": 0.0},
                    "steps": [{"step": "1%", "offered_rps": 1.8, "achieved_rps": 1.8, "p99_ms": 5400.0}]}}
    html = CT.sec_sweep([u], [1], {})
    assert "no knee" in html and ">0.0<" not in html and "no rate met p99 &lt;= 2,000 ms" in html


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
