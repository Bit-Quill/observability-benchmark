# SPDX-License-Identifier: Apache-2.0
"""D-459: where the P95 ratio favours the system the medians do not, every page that shows a median-decided side
with a P95 ratio says both plainly, shows the P95 ratio of the system lower at P95 (at least 1), and the independent
checks recompute the statements; where the two agree the pages are as before (D-441, D-442, D-443)."""
from __future__ import annotations

import html as H
import json
import re
import shutil

import numpy as np

import test_combined_three as TC
import test_publishing as TP
import test_reports as TR
from obench.report import concise, p95two, summary, summarycheck, threesys, threesyscheck, twosyscheck
from test_combined_three import built  # noqa: F401  (the synthetic data the three-system fixture builds on)
from test_threesys import three_sys  # noqa: F401


def _text(t: str) -> str:
    return H.unescape(re.sub(r"<[^>]+>", "", t)).replace("\xa0", " ")


def _spike(ms, k, f):
    """The k largest of a list of timed executions times f: the median (at most half the list) is unchanged, the
    P95 rises."""
    i = sorted(range(len(ms)), key=lambda j: ms[j])[-k:]
    return [round(x * f, 3) if j in i else x for j, x in enumerate(ms)]


# ------------------------------------------------------------------ two-system: the concise tile

def _doc(spike):
    """Three queries, OS-OPT lower on every median; `spike`: OS-OPT's two slowest of 20 executions at 6x, so CH is
    lower at P95."""
    rng = np.random.default_rng(11)
    ex = {}
    for q, a, b in (("Q1", 9.0, 10.0), ("Q2", 18.0, 20.0), ("Q3", 4.5, 5.0)):
        o = [float(round(x, 3)) for x in rng.uniform(a, a * 1.04, 20)]
        c = [float(round(x, 3)) for x in rng.uniform(b, b * 1.04, 20)]
        ex[q] = {"os": _spike(o, 2, 6.0) if spike else o, "ch": c}
    mq = {q: {"geomean": float(np.median(v["os"]) / np.median(v["ch"])), "per_stack": [None], "n": 1, "common": True,
              "os_ms": float(np.median(v["os"])), "ch_ms": float(np.median(v["ch"])),
              "per_stack_os_ms": [float(np.median(v["os"]))], "per_stack_ch_ms": [float(np.median(v["ch"]))],
              "readings": ["lower latency: os"]} for q, v in ex.items()}
    g = float(np.exp(np.mean([np.log(m["geomean"]) for m in mq.values()])))
    return {"runs": [{"run_id": "r1", "rounds": [1]}],
            "merged": {"queries": mq, "common": {"ids": sorted(ex)}, "overall": {"geomean": g, "n": 3, "per_stack": [g]},
                       "categories": {}},
            "tests": {"per_test": {"TC-SER-01": {q: {s: {"rounds": {"1": {"ms": v[s]}}} for s in v}
                                                 for q, v in ex.items()}}}}


def _concise(doc):
    P = p95two.block(doc)
    qs = concise.query_rows(doc, {}, None, P)
    return concise.kpis(doc, qs, [], P) + concise.latency_html(doc, qs, P), P


def test_d459_concise_tile_names_both_sides_when_p95_disagrees():
    doc = _doc(True)
    page, P = _concise(doc)
    g, p = doc["merged"]["overall"]["geomean"], P["overall"]
    assert g < 1 < p["geo"]                                     # OS-OPT lower on medians, CH lower at P95
    t = _text(page)
    want = ("%sat P95 CH is lower: OS-OPT / CH P95 ratio, geometric mean over the 3 queries every round scored (95%% "
            "interval %s–%s); on medians, which decide, OS-OPT has the lower hot latency (median ratio CH / OS-OPT "
            "%s)" % (concise._x(p["geo"]), concise._x(p["lo"]), concise._x(p["hi"]), concise._x(1 / g)))
    assert want in t, t[:600]
    assert "has the lower hot latency: CH latency / OS-OPT latency" not in t     # the old form is gone
    assert 'data-k="t|ov|lead"' not in page and 'data-k="t|ov|lead95" data-v="%r"' % p["geo"] in page
    res = twosyscheck.check({"concise": page}, doc)
    assert res["differences"] == 0, res["diffs"]
    # planted wrong statements: the side swapped, the statement left out, the old tile back
    bad = page.replace('data-k="t|ov|side95" data-v="ch">CH', 'data-k="t|ov|side95" data-v="os">OS-OPT')
    assert {d["key"] for d in twosyscheck.check({"concise": bad}, doc)["diffs"]} == {"t|ov|side95"}
    bad = re.sub(r'<span class="pd" data-k="t\|ov\|side50"[^>]*>.*?</span>', "OS-OPT", page)
    assert {d["key"] for d in twosyscheck.check({"concise": bad}, doc)["diffs"]} == {"t|ov|side50"}
    old = page.replace('data-k="t|ov|lead95"', 'data-k="t|ov|lead"')
    assert "t|ov|lead" in {d["key"] for d in twosyscheck.check({"concise": old}, doc)["diffs"]}


def test_d459_concise_tile_is_unchanged_when_p95_agrees():
    doc = _doc(False)
    page, P = _concise(doc)
    assert doc["merged"]["overall"]["geomean"] < 1 and P["overall"]["geo"] < 1
    t = _text(page)
    assert "OS-OPT has the lower hot latency: CH latency / OS-OPT latency, P95 ratio, geometric mean over the 3 " \
           "queries every round scored (95% interval" in t
    assert 'class="pd"' not in page and "t|ov|lead95" not in page and 'data-k="t|ov|lead"' in page
    assert twosyscheck.check({"concise": page}, doc)["differences"] == 0
    # a statement of disagreement where there is none is a difference
    bad = page.replace('data-k="t|ov|lead"', 'data-k="t|ov|lead95"')
    assert twosyscheck.check({"concise": bad}, doc)["differences"] > 0
    assert concise.p95_against(0.9, 1.0) is None and concise.p95_against(1.2, 0.8) == "os"
    assert concise.p95_against(0.9, 1.1) == "ch" and concise.p95_against(None, 1.1) is None


# ------------------------------------------------------------------ two-system: both views of a built report

def test_d459_full_and_concise_views_of_a_built_report(tmp_path, monkeypatch):
    """The synthetic two-round campaign (test_reports._build) with timed executions recorded: CH lower on every
    median, OS-OPT lower at P95 (ClickHouse's two slowest of 20 executions at 30x)."""
    orig = TR.make_unit
    rng = np.random.default_rng(5)

    def unit(run, name, res, status="done", typ="serial"):
        if "-TC-SER-01-" in name:
            s = name.rsplit("-", 1)[1]
            res = {"queries": {q: dict(v, hot=_spike([round(v["summary"]["p50"] * x, 3) for x in
                                                      rng.uniform(0.99, 1.01, 20)], 2, 30.0) if s == "ch" else
                                       [round(v["summary"]["p50"] * x, 3) for x in rng.uniform(0.99, 1.01, 20)])
                               for q, v in res["queries"].items()}}
        orig(run, name, res, status, typ)
        if "-TC-SER-01-" in name:     # the round in the attempt manifest, as the conductor writes it
            am = json.loads((run / name / "a1" / "manifest.json").read_text())
            (run / name / "a1" / "manifest.json").write_text(json.dumps(dict(am, round=int(name.split("-")[0][1:]))))
    monkeypatch.setattr(TR, "make_unit", unit)
    out = TR._build(tmp_path)
    doc = json.loads((out / "campaign-report.json").read_text())
    P = p95two.block(doc)
    assert doc["merged"]["overall"]["geomean"] > 1 > P["overall"]["geo"]
    assert twosyscheck.check_dir(str(out))["differences"] == 0
    full, con = (out / "index.html").read_text(), (out / "concise.html").read_text()
    assert ("The two point different ways: on medians, which decide, CH has the lower hot latency; at P95 OS-OPT is "
            "lower.") in _text(full)
    assert "at P95 OS-OPT is lower: CH / OS-OPT P95 ratio" in _text(con)
    assert "on medians, which decide, CH has the lower hot latency (median ratio OS-OPT / CH" in _text(con)
    v = 1 / P["overall"]["geo"]
    assert 'data-k="t|ov|lead95" data-v="%r">%s' % (v, concise._x(v)) in con and v > 1
    bad = full.replace('data-k="t|ov|side95" data-v="os"', 'data-k="t|ov|side95" data-v="ch"')
    assert {d["key"] for d in twosyscheck.check({"full": bad}, doc)["diffs"]} == {"t|ov|side95"}


# ------------------------------------------------------------------ the campaign summary

def _summary_input(tmp_path, spike):
    a = TP.make_report(tmp_path / "in", "camp", "XS", "XS", "W1", "xs-r", 1.0, 1)
    f = a / "campaign-report.json" if a.is_dir() else a
    doc = json.loads(f.read_text())
    doc["runs"][0]["rounds"] = [1]               # the round the run's TC-SER-01 records are under (as merged reports)
    for q, m in doc["merged"]["queries"].items():      # the per-round medians a merged report records (D-442 reads them)
        m.update(per_stack_os_ms=[m["os_ms"]], per_stack_ch_ms=[m["ch_ms"]])
    if spike:                    # ClickHouse's two slowest of 20 at 20x: CH stays lower on medians, OS-OPT at P95
        for q, v in doc["tests"]["per_test"]["TC-SER-01"].items():
            v["ch"] = TP._sys(_spike(v["ch"]["rounds"]["1"]["ms"], 2, 20.0))
    f.write_text(json.dumps(doc))
    return a


def test_d459_summary_names_both_sides_when_p95_disagrees(tmp_path):
    a = _summary_input(tmp_path, True)
    out = tmp_path / "out"
    assert summary.write([str(a)], str(out), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    m = summary.run_model(summary.load_inputs([str(a)])[0])
    assert m["head"]["geomean"] > 1 > m["ov95"]["geo"]
    t = _text(page)
    want = "CH faster on medians; OS lower at P95, %s" % summary.fx(m["ov95"]["geo"])
    assert want in t and ("OS %s lower latency at P95" % summary.lower(m["ov95"]["geo"])) in t
    assert "CH faster, P95 OS" not in t
    bad = page.replace(want, "CH faster, P95 OS %s" % summary.fx(m["ov95"]["geo"]))
    assert summarycheck.check(bad, [str(a)])["diffs"]
    bad = page.replace("OS %s lower latency at P95" % summary.lower(m["ov95"]["geo"]),
                       "%s lower latency at P95" % summary.lower(m["ov95"]["geo"]))
    assert summarycheck.check(bad, [str(a)])["diffs"]


def test_d459_summary_is_unchanged_when_p95_agrees(tmp_path):
    a = _summary_input(tmp_path, False)
    out = tmp_path / "out"
    assert summary.write([str(a)], str(out), log=lambda s: None) == 0
    t = _text((out / "summary.html").read_text())
    m = summary.run_model(summary.load_inputs([str(a)])[0])
    assert m["head"]["geomean"] > 1 and m["ov95"]["geo"] > 1
    assert ("CH faster, P95 %s" % summary.fx(m["ov95"]["geo"])) in t and "on medians;" not in t
    assert ("%s lower latency at P95" % summary.lower(m["ov95"]["geo"])) in t
    assert ("CH %s lower latency at P95" % summary.lower(m["ov95"]["geo"])) not in t


# ------------------------------------------------------------------ the N-system page

def _nsys(three_sys, tmp_path, spike):  # noqa: F811
    """Job 1's OS-OPT with its two slowest of 12 executions at 4x: OS-OPT stays lower than OS-GEN on medians (OS-GEN
    is OS-OPT x 1.3), OS-GEN is lower at P95."""
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    if spike:
        f = a / "campaign-report.json"
        doc = json.loads(f.read_text())
        for q, v in doc["tests"]["per_test"]["TC-SER-01"].items():
            r = v["os"]["rounds"]["1"]
            r["ms"] = _spike(r["ms"], 2, 4.0)
        f.write_text(json.dumps(doc))
    out = tmp_path / "out"
    assert threesys.write(str(a), str(b), str(out), log=lambda s: None) == 0
    return a, b, out, json.loads((out / "report-3sys.json").read_text())


def test_d459_n_system_matrix_and_pair_line_name_both_sides(three_sys, tmp_path):  # noqa: F811
    a, b, out, M = _nsys(three_sys, tmp_path, True)
    P = M["pairs"]["gen_opt"]
    assert P["geo"] > 1 and P["lo"] > 1 and P["p95"]["geo"] < 1   # OS-OPT lower on medians, OS-GEN at P95
    pages = {n: (out / f).read_text() for n, f in (("concise", "concise.html"), ("full", "index.html"))}
    v = 1 / P["p95"]["geo"]
    for name, page in pages.items():
        t = _text(page)
        # the matrix, both cells of the pair: the P95 ratio of OS-GEN, the P95-lower system, at least 1
        assert ("on medians lower on OS-OPT; at P95 lower on OS-GEN: %s" % threesys_page_fx(v)) in t, name
        assert ("by the median rule lower on OS-OPT; at P95 lower on OS-GEN.") in t, name
        assert not re.search(r"\b0\.\d\d× lower on", t), name
    res = threesyscheck.check(pages, str(a / "campaign-report.json"), str(b / "campaign-report.json"))
    assert res["differences"] == 0, res["diffs"][:5]
    # planted: the side swapped; the statement removed (the old cell form)
    bad = {n: p.replace('|mx|gen|opt|side95" data-v="gen"', '|mx|gen|opt|side95" data-v="opt"') for n, p in
           pages.items()}
    ks = {d["key"] for d in threesyscheck.check(bad, str(a / "campaign-report.json"),
                                                str(b / "campaign-report.json"))["diffs"]}
    assert ks == {"c|mx|gen|opt|side95", "f|mx|gen|opt|side95"}, ks
    bad = {n: re.sub(r'<span class="n" data-k="[cf]\|po\|gen_opt\|side95"[^>]*>[^<]*</span>', "OS-GEN", p)
           for n, p in pages.items()}
    ks = {d["key"] for d in threesyscheck.check(bad, str(a / "campaign-report.json"),
                                                str(b / "campaign-report.json"))["diffs"]}
    assert ks == {"c|po|gen_opt|side95", "f|po|gen_opt|side95"}, ks


def threesys_page_fx(v):
    from obench.report.combined.fmt import fx2
    return H.unescape(fx2(v))


def test_d459_n_system_page_is_unchanged_when_p95_agrees(three_sys, tmp_path):  # noqa: F811
    a, b, out, M = _nsys(three_sys, tmp_path, False)
    P = M["pairs"]["gen_opt"]
    assert P["geo"] > 1 and P["p95"]["geo"] > 1
    v = P["p95"]["geo"]
    for f in ("concise.html", "index.html"):
        p = (out / f).read_text()
        assert "side95" not in p and "side50" not in p, f
        assert ("%s lower on" % threesys_page_fx(v)) in _text(p), f
        assert "at P95 lower on" not in _text(p), f


# ------------------------------------------------------------------ the combined page

def test_d459_combined_page_shows_signed_figures_and_no_side_beside_a_p95_ratio(tmp_path, monkeypatch):
    """The combined page names no system beside a P95 ratio: a pair's figure is the signed percent of the first
    system over the second (+ slower), its median figure beside it, so a P95 figure that points the other way reads
    as such. Built on the D-418 synthetic records with OS-OPT's two slowest of 12 executions at 4x."""
    orig = TC._run

    def run(raw, stack, run_, hot, *a, **k):
        if run_.endswith("-r1"):
            hot = {"os": {q: _spike(v, 2, 4.0) for q, v in hot["os"].items()}, "ch": hot["ch"]}
        return orig(raw, stack, run_, hot, *a, **k)
    orig_rep = TC._report

    def rep(path, run_, stack, tier, hot, *a, **k):
        if run_.endswith("-r1"):
            hot = {"os": {q: _spike(v, 2, 4.0) for q, v in hot["os"].items()}, "ch": hot["ch"]}
        return orig_rep(path, run_, stack, tier, hot, *a, **k)
    monkeypatch.setattr(TC, "_run", run)
    monkeypatch.setattr(TC, "_report", rep)
    tmp = tmp_path
    raw = tmp / "raw"
    data = {"XS": TC._stack(tmp, raw, "st1", "XS", "XS", 1, True)}
    state = {"campaign_reports": {}, "jobs": {}}
    for g, (run_, p) in data["XS"]["reps"].items():
        state["campaign_reports"][g] = {"state": "ready", "dir": p.parent.name, "built_from": {"j-" + g: {"run": run_}}}
        state["jobs"]["j-" + g] = {"run": "st1"}
    (tmp / "home" / "state").mkdir(parents=True)
    (tmp / "home" / "state" / "campaign-state.json").write_text(json.dumps(state))
    from obench.report.combined import three
    assert three.write3(["camp-a"], {"camp-a": str(tmp / "home")}, str(tmp / "out"), raw_dir=str(raw), fetch=False,
                        bucket="b", log=lambda s: None) == 0          # the independent check found no difference
    M = json.loads((tmp / "out" / "model.json").read_text())
    P = M["blocks"][0]["pairs"]["gen_opt"]
    assert P["geo"] > 1 > P["p95"]["geo"]                             # medians: OS-OPT lower; P95: OS-GEN lower
    kv = {x["k"]: x for x in json.loads((tmp / "out" / "page-numbers.json").read_text())}
    assert kv["W1|XS|pair|gen_opt|p95|geo"]["text"].startswith("\u2212")       # OS-GEN takes less time at P95
    assert kv["W1|XS|pair|gen_opt|geo"]["text"].startswith("+")                # and more on medians
