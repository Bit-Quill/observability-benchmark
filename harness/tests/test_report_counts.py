# SPDX-License-Identifier: Apache-2.0
"""The round report's latency tile counts the scored set, as the geomean beside it does (test-strategy section 8);
the campaign report shows the extra-round rule (test-plan section 10) per system and flags a fourth round."""
import json
import os
import re
import shutil

from obench import catalog, cli
from obench.report.build import build
from obench.report.campaign import build_campaign, extra_round, extra_round_html

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
TILE = re.compile(r'<div class="v">(\d+) / (\d+) / (\d+)</div><div class="l">scored queries with lower latency')


def _read(path):
    return json.loads(path.read_text())


def _write(path, doc):
    path.write_text(json.dumps(doc))


def _counts(per_query, ids):
    es = [per_query[q] for q in ids]
    return (sum(1 for e in es if e["called"] and e["ratio"] < 1), sum(1 for e in es if e["called"] and e["ratio"] > 1),
            sum(1 for e in es if not e["called"]))


def test_the_latency_tile_counts_only_scored_queries(tmp_path):
    os.environ["OBENCH_BOOT"] = "200"
    root = tmp_path / "runs"
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only", "TC-VAL-01,TC-SER-01",
                     "--env", "fake", "--runs", str(root), "--run-id", "c"]) == 0
    run = root / "c"
    shutil.rmtree(run / "report", ignore_errors=True)
    v1 = run / "r1-TC-VAL-01-both" / "a1" / "validation.json"
    doc = _read(v1)
    res_p = run / "r1-TC-SER-01-os" / "a1" / "result.json"
    res = _read(res_p)
    q = next(q for q in catalog.load().ids() if doc["summary"].get(q, {}).get("scored") and res["queries"].get(
        q, {}).get("hot"))
    doc["summary"][q].update(outcome="mismatch", scored=False)       # excluded by the answer gate
    _write(v1, doc)
    res["queries"][q]["hot"] = [x * 20 for x in res["queries"][q]["hot"]]   # a called difference: CH lower latency
    _write(res_p, res)
    build(str(run))
    rj = _read(run / "report" / "report.json")
    pq = rj["per_query"]
    assert pq[q]["called"] and pq[q]["ratio"] > 1
    scored = [x for x in pq if x != q and doc["summary"].get(x, {}).get("scored")]
    m = TILE.search((run / "report" / "index.html").read_text())
    assert m, "the tile is labelled as counting scored queries"
    got = tuple(int(x) for x in m.groups())
    assert got == _counts(pq, scored) and sum(got) == rj["overall"]["n"]
    assert got != _counts(pq, list(pq))


def _runs(meds):
    """Campaign run summaries from {qid: [(os median, ch median) per round]}."""
    n = len(next(iter(meds.values())))
    return [{"per_query": {q: {"os_median": v[i][0], "ch_median": v[i][1]} for q, v in meds.items()}}
            for i in range(n)]


def test_extra_round_flags_a_fourth_round_when_too_many_queries_vary():
    stable = {"Q%d" % i: [(10.0, 20.0)] * 3 for i in range(1, 7)}
    vary = [(10.0, 20.0), (10.0, 30.0), (10.0, 14.0)]
    er = extra_round(_runs(dict(stable, Q7=[(10.0, 20.0)] * 3, Q8=[(10.0, 20.0)] * 3, Q9=vary)))
    assert er["ch"]["over"] == ["Q9"] and er["os"]["over"] == [] and not er["extra_round"]   # 1 of 9
    assert "fourth round" not in extra_round_html(er).split("</p>", 1)[1]
    er = extra_round(_runs(dict(stable, Q7=vary, Q8=vary)))                                  # 2 of 8 on CH
    assert er["ch"]["extra_round"] and not er["os"]["extra_round"] and er["ask"]
    html = extra_round_html(er)
    assert "The test plan asks for a fourth round." in html and "OS-OPT 0 of 8, CH 2 of 8" in html
    assert '<td>Q7</td><td class="n">0.0%</td><td>37.9% (over)</td>' in html
    four = extra_round(_runs(dict(stable, Q7=vary + [(10.0, 20.0)], Q8=vary + [(10.0, 20.0)],
                                  **{q: v + [(10.0, 20.0)] for q, v in stable.items()})))
    assert four["extra_round"] and not four["ask"] and "already has 4" in extra_round_html(four)


def test_the_campaign_report_carries_the_extra_round_rule(tmp_path):
    from test_report_viz import main_run
    paths = []
    for i, (rid, ch) in enumerate((("rs-a1", 20.0), ("rs-b1", 30.0))):
        run = main_run(tmp_path, rid, i + 1, 1.0)[0]
        rp = run / "report" / "report.json"
        rep = _read(rp)
        rep["per_query"]["A1"].update(os_median=10.0, ch_median=ch)      # CH's A1 median varies between rounds
        rep["per_query"]["QA1"].update(os_median=5.0, ch_median=8.0)
        _write(rp, rep)
        paths.append(str(run))
    out = tmp_path / "out"
    build_campaign(paths, str(out), name="synthetic")
    doc = _read(out / "campaign-report.json")
    assert doc["extra_round"]["ch"]["over"] == ["A1"] and doc["extra_round"]["ask"]
    assert "The test plan asks for a fourth round." in (out / "index.html").read_text()
