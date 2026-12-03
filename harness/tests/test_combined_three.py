# SPDX-License-Identifier: Apache-2.0
"""D-418: the three-system combined page (ClickHouse, OS-OPT, OS-GEN) on synthetic raw records: the computed figures,
the query-set rule, the verdicts of the OS-GEN pairs, the independent check (0 differences, and a planted error
found) and the explicit option that keeps the two-system page as it is."""
from __future__ import annotations

import copy
import json
import math
import zlib

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import stats
from obench.report import combined3check
from obench.report import combined as comb
from obench.report.combined import collect, three

QS = ["Q0", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6"]          # Q0 is an unscored catalog query
BASE = {"Q0": 2.0, "Q1": 10.0, "Q2": 30.0, "Q3": 50.0, "Q4": 8.0, "Q5": 20.0, "Q6": 12.0}
CH_F = {"Q0": 0.5, "Q1": 0.5, "Q2": 0.6, "Q3": 0.4, "Q4": 0.7, "Q5": 0.5, "Q6": 1.0}    # ClickHouse / OS-OPT
GEN_F = 1.3                                               # OS-GEN = OS-OPT x 1.3
N_HOT = 12
SETTINGS = {"search.concurrent.max_slice_count": {"value": "16", "source": "persistent"},
            "indices.query.bool.max_clause_count": {"value": "1024", "source": "default"}}


def _parquet(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = {k: [r.get(k) for r in rows] for k in ("qid", "purpose", "status", "latency_ms", "http_status", "new_conn",
                                                   "error", "t_start_ns")}
    pq.write_table(pa.table(cols), str(path))


def _unit(rdir, unit, result, rows=None):
    d = rdir / unit / "a1"
    d.mkdir(parents=True, exist_ok=True)
    (rdir / unit / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [
        {"attempt": 1, "status": "done", "started": "2026-12-01T00:00:00Z", "ended": "2026-12-01T00:10:00Z"}]}))
    (d / "result.json").write_text(json.dumps(result))
    if rows is not None:
        _parquet(d / "requests.parquet", rows)


def _times(rng, lo):
    return [float(round(x, 3)) for x in rng.uniform(lo, lo * 1.15, N_HOT)]


def _run(raw, stack, run, hot, fails, first, aa, sto, ing, mode, ch_units=True):
    """One run's raw records. hot/fails/first: {side: {q: ...}}; sto/ing: {side: ...}."""
    rdir = raw / stack / "conductor" / run
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "env.redacted.json").write_text(json.dumps({"os": {"engine_mode": mode, "domain": "obench-" + run}}))
    for s, sfx in (("os", "os"), ("ch", "cs")):
        rows, i = [], 0
        for q in QS:
            rows.append({"qid": q, "purpose": "warmup", "status": "ok", "latency_ms": 1.0, "http_status": 200,
                         "new_conn": False, "error": None, "t_start_ns": i})
            i += 1
            for v in hot[s][q]:
                rows.append({"qid": q, "purpose": "hot", "status": "ok", "latency_ms": v, "http_status": 200,
                             "new_conn": False, "error": None, "t_start_ns": i})
                i += 1
            for v in fails[s].get(q, []):
                rows.append({"qid": q, "purpose": "hot", "status": "timeout", "latency_ms": v, "http_status": None,
                             "new_conn": False, "error": "read timeout=60", "t_start_ns": i})
                i += 1
        _unit(rdir, "r1-TC-SER-01-" + sfx, {"queries": {q: {"hot": hot[s][q], "errors": len(fails[s].get(q, []))}
                                                         for q in QS}}, rows)
        rows2 = [{"qid": q, "purpose": "first_run", "status": "ok", "latency_ms": first[s][q], "http_status": 200,
                  "new_conn": False, "error": None, "t_start_ns": k} for k, q in enumerate(QS)]
        _unit(rdir, "r1-TC-SER-02-" + sfx, {"queries": {q: {"status": "ok", "ms": first[s][q]} for q in QS}}, rows2)
        _unit(rdir, "r1-TC-AA-01-" + sfx, {"drift_p90": aa[s], "drift": {}, "passes": [{}, {}]})
        if s == "os" or ch_units:
            _unit(rdir, "r1-TC-ING-01-" + sfx, {"rows": 1000, "seconds": 1000 / ing[s], "rows_per_s": ing[s],
                                                "targets": {}})
            _unit(rdir, "r1-TC-STO-01-" + sfx, {
                "read_at": "2026-12-01T00:20:00Z", "cluster": {"shards": 6, "replicas_per_shard": 0},
                "targets": {"logs": {"bytes": sto[s][0], "rows": 600, "index": "obench-logs", "pri": 6, "rep": 0},
                            "spans": {"bytes": sto[s][1], "rows": 400, "index": "obench-spans", "pri": 6, "rep": 0}},
                "dataset": {"logs": {"manifest_bytes": 500, "manifest_rows": 600},
                            "spans": {"manifest_bytes": 300, "manifest_rows": 400}}})
    for t in ("TC-VAL-01", "TC-VAL-02"):
        _unit(rdir, "r1-%s-both" % t, {"counts": {"match": 6, "differ": 0}, "excluded": [], "status": "ok"})
    return rdir


def _report(path, run, stack, tier, hot, fails, first, aa, sto, ing, mode, answers):
    """A merged report holding what model.build and the job-2 checks compare: the run's own scoring of `os` against
    `ch` (bootstrap seeds in the scoring's order, the noise limit max(5%, A/A drift p90))."""
    failed = sorted(q for q in QS if fails["os"].get(q) or fails["ch"].get(q))
    unsc = {"Q0": "a request-path reference"}
    scored_ids = [q for q in QS if q not in unsc and q not in answers and q not in failed]
    order = [q for q in QS if q not in unsc] + [q for q in QS if q in unsc]
    thr = max(0.05, aa["os"], aa["ch"])
    blk, mq = {}, {}
    for i, q in enumerate(order):
        b = collect.boot(hot["os"][q], hot["ch"][q], i, 0)
        r = float(np.median(hot["os"][q])) / float(np.median(hot["ch"][q]))
        called = (b["ratio_lo"] > 1 or b["ratio_hi"] < 1) and abs(r - 1) > thr
        rd = ("lower latency: " + ("os" if r < 1 else "ch")) if called else "no measurable difference"
        blk[q] = {"ratio": r, "lo": b["ratio_lo"], "hi": b["ratio_hi"], "threshold": thr, "reading": rd}
        mq[q] = {"os_ms": float(np.median(hot["os"][q])), "ch_ms": float(np.median(hot["ch"][q])), "readings": [rd]}
    sc = [q for q in scored_ids if q not in failed]
    geom = float(np.exp(np.mean([np.log(blk[q]["ratio"]) for q in sc])))
    ser = {q: {s: {"rounds": {"1": {"ms": hot[s][q], "p90": float(np.percentile(hot[s][q], 90)),
                                    "p99": float(np.percentile(hot[s][q], 99)), "errors": len(fails[s].get(q, []))}}}
               for s in ("os", "ch")} for q in QS}
    hw = {"os": {"domain_config": {"data_nodes": {"count": 3, "instance_type": "r8g.2xlarge.search"},
                                   "masters": {"count": 3, "instance_type": "m8g.large.search"},
                                   "ebs": {"gb": 500, "iops": 3000, "throughput": 250}, "engine_mode": mode}},
          "ch": {"hosts": [{"instance_type": "r8g.2xlarge"}] * 3, "data": {"gb": 500, "iops": 3000, "throughput": 250}},
          "clients": [{"instance_type": "c8g.2xlarge"}] * 2, "region": "eu-west-1", "az_id": "euw1-az1"}
    rep = {"runs": [{"run_id": run, "stack": stack, "scored_ids": scored_ids,
                     "excluded": {"answers": list(answers), "failed": failed},
                     "exclusion_reasons": {q: "answers differed" for q in answers},
                     "overall": {"geomean": geom, "lo": geom * 0.9, "hi": geom * 1.1, "n": len(sc)},
                     "service_software": "OpenSearch_3_9_R20261119-P2"}],
           "workload": {"id": "w1"},
           "catalog": {"titles": {q: "query %s" % q for q in QS}, "categories": {}, "unscored": unsc,
                       "labels": {}, "order": []},
           "merged": {"queries": mq}, "summary": {"runs": {run: {"queries": blk}}, "examples": {}},
           "tests": {"per_test": {
               "TC-SER-01": ser,
               "TC-SER-02": {q: {s: {"rounds": {"1": first[s][q]}} for s in ("os", "ch")} for q in QS},
               "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": sum(sto["os"])},
                                                         "ch_disk": {"total": sum(sto["ch"])}}}}},
               "TC-ING-01": {"os": {"mean_rows_per_s": ing["os"]}, "ch": {"mean_rows_per_s": ing["ch"]}},
               "TC-VAL-01": {"1": {"counts": {"match": 6, "differ": 0}}},
               "TC-VAL-02": {"1": {"counts": {"match": 6, "differ": 0}}}},
               "cost": {"1": {"sut_usd_per_h": {"os": 5.83, "ch": 3.16}}},
               "serial_params": {"warmup": 3, "max_iter": 20, "max_s": 120, "min_iter": 5, "timeout_s": 60}},
           "systems": {"datasets": {tier: {}}, "hardware": {run: hw},
                       "versions": {run: {"os_version_number": "3.9", "ch_versions": ["26.10.5.57"]}},
                       "os_cluster_settings": {run: {"timed": {"start": SETTINGS, "end": SETTINGS}, "changed": []}}}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rep))


def _stack(tmp, raw, stack, label, tier, seed, ch_units):
    """Job 1 (OS-OPT + ClickHouse) and job 2 (OS-GEN + ClickHouse again) of one stack; returns the generated data."""
    rng = np.random.default_rng(seed)
    opt = {q: _times(rng, BASE[q]) for q in QS}
    ch = {q: _times(rng, BASE[q] * CH_F[q]) for q in QS}
    gen = {q: [float(round(v * GEN_F, 3)) for v in _times(rng, BASE[q])] for q in QS}
    ch2 = {q: [float(round(v * 1.02, 3)) for v in ch[q]] for q in QS}
    first = lambda h: {q: float(round(max(h[q]) * 1.5, 3)) for q in QS}  # noqa: E731
    no = {"os": {}, "ch": {}}
    gen_fail = {"os": {"Q4": [60000.0, 60000.0]}, "ch": {}}           # OS-GEN: two timeouts on Q4
    sto1 = {"os": (3000, 2000), "ch": (1000, 900)}
    sto2 = {"os": (4000, 2500), "ch": (1000, 900)}
    runs = {"opt": "%s-r1" % stack, "gen": "%s-r2" % stack}
    _run(raw, stack, runs["opt"], {"os": opt, "ch": ch}, no, {"os": first(opt), "ch": first(ch)},
         {"os": 0.03, "ch": 0.04}, sto1, {"os": 100.0, "ch": 900.0}, "OPTIMIZED")
    _run(raw, stack, runs["gen"], {"os": gen, "ch": ch2}, gen_fail, {"os": first(gen), "ch": first(ch2)},
         {"os": 0.06, "ch": 0.04}, sto2, {"os": 80.0, "ch": 900.0}, "GENERAL", ch_units=ch_units)
    reps = {}
    for g, run, h, f, a, s, i, m, ans in (
            (label, runs["opt"], {"os": opt, "ch": ch}, no, {"os": 0.03, "ch": 0.04}, sto1, {"os": 100.0, "ch": 900.0},
             "OPTIMIZED", ["Q2"]),
            (label + "-GEN", runs["gen"], {"os": gen, "ch": ch2}, gen_fail, {"os": 0.06, "ch": 0.04}, sto2,
             {"os": 80.0, "ch": 900.0}, "GENERAL", ["Q5"])):
        p = tmp / "home" / "www" / "reports" / ("camp-" + g.lower()) / "campaign-report.json"
        _report(p, run, stack, tier, h, f, {"os": first(h["os"]), "ch": first(h["ch"])}, a, s, i, m, ans)
        reps[g] = (run, p)
    return {"opt": opt, "ch": ch, "gen": gen, "ch2": ch2, "runs": runs, "reps": reps}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("three")
    raw = tmp / "raw"
    data = {"XS": _stack(tmp, raw, "st1", "XS", "XS", 1, True),
            "S-A": _stack(tmp, raw, "st2", "S-A", "S", 2, False)}
    state = {"campaign_reports": {}, "jobs": {}}
    for label, d in data.items():
        for g, (run, p) in d["reps"].items():
            jid = "job-" + g.lower()
            state["campaign_reports"][g] = {"state": "ready", "dir": p.parent.name, "built_from": {jid: {"run": run}}}
            state["jobs"][jid] = {"run": "st1" if label == "XS" else "st2"}
    (tmp / "home" / "state").mkdir(parents=True)
    (tmp / "home" / "state" / "campaign-state.json").write_text(json.dumps(state))
    out = tmp / "out"
    logs = []
    rc = three.write3(["camp-a"], {"camp-a": str(tmp / "home")}, str(out), raw_dir=str(raw), fetch=False,
                      bucket="b", log=logs.append)
    return {"tmp": tmp, "raw": raw, "out": out, "rc": rc, "data": data, "logs": logs}


def _blocks(b):
    M = json.loads((b["out"] / "model.json").read_text())
    return {x["label"]: x for x in M["blocks"]}, M


def _spec(b):
    out = []
    for label, d in b["data"].items():
        out.append({"wl": "W1", "label": label, "label_gen": label + "-GEN", "stack": "st1" if label == "XS" else "st2",
                    "run": d["runs"]["opt"], "run_gen": d["runs"]["gen"], "report": str(d["reps"][label][1]),
                    "report_gen": str(d["reps"][label + "-GEN"][1]), "campaign": "camp-a"})
    return out


def test_three_way_page_is_built_and_the_independent_check_finds_no_difference(built):
    assert built["rc"] == 0, built["logs"]
    chk = json.loads((built["out"] / "check.json").read_text())
    kv = json.loads((built["out"] / "page-numbers.json").read_text())
    assert chk["diffs"] == [] and chk["checked"] >= 2 * len(kv) - 10 and len(kv) > 200
    html = (built["out"] / "summary.html").read_text()
    assert "OS-GEN" in html and "OS-OPT" in html and 'id="licences"' in html and "d3 (ISC" not in html
    assert "Where the numbers come from" in html and "<!--COMBINED-CHECK-->" not in html
    man = json.loads((built["out"] / "summary.json").read_text())
    assert man["kind"] == "combined-three" and man["check"]["differences"] == 0 and len(man["runs"]) == 4


def test_query_sets_follow_the_rule(built):
    B, _ = _blocks(built)
    x = B["XS"]
    # Q0 unscored everywhere; Q2: job 1's answers differed -> OS-OPT; Q4: OS-GEN timed out; Q5: job 2's answers
    assert x["scored"] == {"ch": ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"], "opt": ["Q1", "Q3", "Q4", "Q5", "Q6"],
                           "gen": ["Q1", "Q2", "Q3", "Q6"]}
    assert x["three"] == ["Q1", "Q3", "Q6"]
    assert {k: v["queries"] for k, v in x["pairs"].items()} == {
        "opt_ch": ["Q1", "Q3", "Q4", "Q5", "Q6"], "gen_ch": ["Q1", "Q2", "Q3", "Q6"], "gen_opt": ["Q1", "Q3", "Q6"]}
    assert x["left"]["gen"]["Q4"][0] == "failed" and len(x["left"]["gen"]["Q4"][1]) == 2
    assert x["left"]["gen"]["Q5"][0] == "answers" and x["left"]["opt"]["Q2"][0] == "answers"
    assert x["dom"]["opt"]["mode"] == "OPTIMIZED" and x["dom"]["gen"]["mode"] == "GENERAL"


def test_figures_are_computed_from_the_records(built):
    B, _ = _blocks(built)
    for label, d in built["data"].items():
        x = B[label]
        med = {s: {q: float(np.median(d[s][q])) for q in QS} for s in ("opt", "ch", "gen", "ch2")}
        for q in QS:
            for s in ("opt", "ch", "gen", "ch2"):
                assert x["queries"][q]["med"][s] == pytest.approx(med[s][q], rel=1e-12)
        g = lambda xs: math.exp(sum(math.log(v) for v in xs) / len(xs))  # noqa: E731
        for s in ("ch", "opt", "gen"):
            assert x["gm"][s] == pytest.approx(g([med[s][q] for q in x["three"]]), rel=1e-12)
        for k, (a, c) in (("opt_ch", ("opt", "ch")), ("gen_ch", ("gen", "ch")), ("gen_opt", ("gen", "opt"))):
            P = x["pairs"][k]
            assert P["geo"] == pytest.approx(g([med[a][q] / med[c][q] for q in P["queries"]]), rel=1e-12)
            assert sum(P["count"].values()) == P["n"] == len(P["queries"])
        # OS-GEN is OS-OPT x 1.3 on other samples: about +30% over OS-OPT, and ClickHouse faster than OS-GEN
        assert 1.2 < x["pairs"]["gen_opt"]["geo"] < 1.4 and x["pairs"]["gen_ch"]["geo"] > 1.5
        # the pair noise limits: max(5%, the drift p90 of each system): 4% / 3% / 6%
        assert x["pairs"]["opt_ch"]["thr"] == 0.05 and x["pairs"]["gen_ch"]["thr"] == 0.06
        sp = [med["ch2"][q] / med["ch"][q] for q in x["scored"]["ch"]]
        assert x["spread"]["n"] == len(sp) and x["spread"]["geo"] == pytest.approx(g(sp), rel=1e-12)
        assert x["sto"]["opt"]["total"] == 5000 and x["sto"]["gen"]["total"] == 6500 and x["sto"]["ch"]["total"] == 1900
        assert x["ing"]["gen"]["rows_per_s"] == 80.0 and x["ing"]["ch"]["rows_per_s"] == 900.0
    # job 2 of S-A has no ClickHouse load or storage unit; job 2 of XS has
    assert B["S-A"]["sto"]["ch2"] is None and B["XS"]["sto"]["ch2"]["total"] == 1900


def test_os_gen_verdicts_are_the_compare_query_rule_with_the_documented_seeds(built):
    B, _ = _blocks(built)
    x, d = B["XS"], built["data"]["XS"]
    for k, (a, c) in (("gen_ch", ("gen", "ch")), ("gen_opt", ("gen", "opt"))):
        for q in x["pairs"][k]["queries"]:
            got = x["queries"][q]["cmp"][k]
            seed = zlib.crc32(("%s:%s:%s" % (k, d["runs"]["gen"], q)).encode())
            ref = stats.compare_query([d[a][q]], [d[c][q]], B=10000, seed=seed, aa_p90=x["pairs"][k]["thr"])
            assert (got["lo"], got["hi"]) == (ref["lo"], ref["hi"]) and got["ratio"] == pytest.approx(ref["ratio"])
            want = {"lower latency: os": a, "lower latency: ch": c, "no measurable difference": "nd"}[ref["reading"]]
            assert got["faster"] == want
    # OS-OPT / ClickHouse is job 1's own scoring: the merged report's verdicts and intervals
    rep = json.loads(d["reps"]["XS"][1].read_text())["summary"]["runs"][d["runs"]["opt"]]["queries"]
    for q in x["pairs"]["opt_ch"]["queries"]:
        c = x["queries"][q]["cmp"]["opt_ch"]
        assert (c["lo"], c["hi"]) == (rep[q]["lo"], rep[q]["hi"])


def test_the_check_finds_a_planted_error(built):
    kv = json.loads((built["out"] / "page-numbers.json").read_text())
    M = json.loads((built["out"] / "model.json").read_text())
    spec = _spec(built)
    res = combined3check.check(kv, str(built["raw"]), spec, files=M["raw_files"])
    assert res["diffs"] == []
    bad = copy.deepcopy(kv)
    planted = set()
    for x in bad:
        if x["k"] == "W1|XS|pair|gen_ch|geo":
            x["v"] *= 1.001
            planted.add(x["k"])
        elif x["k"] == "W1|S-A|Q3|med|gen":
            x["text"] = "1.0 ms"
            planted.add(x["k"])
        elif x["k"] == "W1|XS|Q4|out|gen":
            x["v"] = "answers"
            planted.add(x["k"])
    bad.append({"k": "W1|XS|unknown", "v": 1, "text": "1"})
    assert len(planted) == 3
    res = combined3check.check(bad, str(built["raw"]), spec, files=M["raw_files"])
    assert {d["key"] for d in res["diffs"]} == planted | {"W1|XS|unknown"}
    # a changed raw file is found too
    p = built["raw"] / "st1" / "conductor" / "st1-r2" / "r1-TC-AA-01-os" / "a1" / "result.json"
    keep = p.read_text()
    try:
        p.write_text(json.dumps({"drift_p90": 0.2, "drift": {}, "passes": [{}, {}]}))
        res = combined3check.check(kv, str(built["raw"]), spec, files=M["raw_files"])
        keys = {d["key"] for d in res["diffs"]}
        assert any(k.startswith("file ") for k in keys) and "W1|XS|aa|gen" in keys
    finally:
        p.write_text(keep)


def test_pairing_and_system_names():
    assert three.system_of("GENERAL") == "gen" and three.system_of("OPTIMIZED") == "opt"
    assert three.system_of(None) == "opt" and three.system_of("general") == "gen"
    j = {"campaign": "c", "wl": "W1", "stack": "s", "tier": "XS"}
    a, g = dict(j, label="XS"), dict(j, label="XS-GEN")
    assert three.pair_jobs([a, g]) == [(a, g)]
    with pytest.raises(ValueError, match="no group XS-GEN"):
        three.pair_jobs([a])
    with pytest.raises(ValueError, match="no group XS"):
        three.pair_jobs([g])
    with pytest.raises(ValueError, match="one stack"):
        three.pair_jobs([a, dict(g, stack="other")])


def test_only_the_explicit_option_builds_the_three_way_page(monkeypatch):
    calls = []
    monkeypatch.setattr(comb, "write", lambda *a, **k: calls.append(("two", a, k)) or 0)
    monkeypatch.setattr(three, "write3", lambda *a, **k: calls.append(("three", a, k)) or 0)
    assert comb.main(["--combined", "c1", "c2", "--out", "o", "--homes", "c1=/h1", "c2=/h2", "--no-fetch"]) == 0
    assert comb.main(["--combined", "c1", "c2", "--out", "o", "--homes", "c1=/h1", "c2=/h2", "--no-fetch",
                      "--three-way"]) == 0
    assert [c[0] for c in calls] == ["two", "three"]
    assert calls[0][1] == (["c1", "c2"], {"c1": "/h1", "c2": "/h2"}, "o") and calls[0][2] == {
        "raw_dir": None, "fetch": False, "live": False, "live_file": None, "title": None, "bucket": None}
    with pytest.raises(SystemExit):
        comb.main(["--combined", "c1", "--out", "o", "--three-way", "--live"])


def test_d444_the_page_shows_p95_with_the_documented_seeds_and_the_check_recomputes_it(built):
    from obench.report.combined.three_page import P95_NOTE
    B, M = _blocks(built)
    kv = json.loads((built["out"] / "page-numbers.json").read_text())
    html = (built["out"] / "summary.html").read_text()
    assert P95_NOTE in html
    keys = {x["k"] for x in kv}
    x, d = B["XS"], built["data"]["XS"]
    for q in x["three"]:
        for s in ("ch", "opt", "gen"):
            assert x["queries"][q]["p95"][s] == pytest.approx(float(np.percentile(d[s][q], 95)), rel=1e-12)
            assert "W1|XS|%s|p95|%s" % (q, s) in keys
    for k, (a, c) in (("opt_ch", ("opt", "ch")), ("gen_ch", ("gen", "ch")), ("gen_opt", ("gen", "opt"))):
        logs = []
        for q in x["pairs"][k]["queries"]:
            seed = ("p95two:%s:%s" % (d["runs"]["opt"], q)) if k == "opt_ch" else \
                ("p95:%s:%s:%s" % (k, d["runs"]["gen"], q))
            rng = np.random.default_rng(zlib.crc32(seed.encode()))
            r = stats.boot_quantile([d[a][q]], 95, 10000, rng) / stats.boot_quantile([d[c][q]], 95, 10000, rng)
            got = x["queries"][q]["cmp"][k]["p95"]
            assert (got["lo"], got["hi"]) == (float(np.percentile(r, 2.5)), float(np.percentile(r, 97.5)))
            logs.append(np.log(r))
            assert "W1|XS|%s|r95|%s" % (q, k) in keys and "W1|XS|%s|r|%s" % (q, k) in keys   # the median kept
        g = np.exp(np.vstack(logs).mean(axis=0))
        assert x["pairs"][k]["p95"]["lo"] == float(np.percentile(g, 2.5))
        assert "W1|XS|pair|%s|p95|geo" % k in keys and "W1|XS|pair|%s|geo" % k in keys
    bad = copy.deepcopy(kv)
    for y in bad:
        if y["k"] == "W1|XS|pair|gen_opt|p95|geo":
            y["v"] *= 1.001
        elif y["k"] == "W1|S-A|Q3|p95|ch":
            y["text"] = "1.0 ms"
    res = combined3check.check(bad, str(built["raw"]), _spec(built), files=M["raw_files"])
    assert {e["key"] for e in res["diffs"]} == {"W1|XS|pair|gen_opt|p95|geo", "W1|S-A|Q3|p95|ch"}
