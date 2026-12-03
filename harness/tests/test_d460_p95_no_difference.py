# SPDX-License-Identifier: Apache-2.0
"""D-460: where the median rule calls no side and the whole 95% interval of the P95 ratio lies on one side of 1, the
N-system matrix cell and the pair's overall line name the system lower at P95 (the cell also its P95 ratio, at
least 1), and the independent check recomputes the statement, reports its absence or a wrong side, and reports a
side named where no rule calls for one. Where the P95 interval includes 1 the pages are as before (D-459)."""
from __future__ import annotations

import html as H
import json
import re
import shutil

from obench.report import threesys, threesyscheck
from obench.report.combined.fmt import fx2
from test_combined_three import built  # noqa: F401  (the synthetic data the three-system fixture builds on)
from test_threesys import three_sys  # noqa: F401


def _text(t: str) -> str:
    return H.unescape(re.sub(r"<[^>]+>", "", t)).replace("\xa0", " ")


def _fx(v):
    return H.unescape(fx2(v))


def _spike(ms, k, f):
    i = sorted(range(len(ms)), key=lambda j: ms[j])[-k:]
    return [round(x * f, 3) if j in i else x for j, x in enumerate(ms)]


def _nsys(three_sys, tmp_path, spike):  # noqa: F811
    """OS-GEN (job 2) given OS-OPT's (job 1) medians and timed executions, so the median rule calls no side between
    them; `spike`: OS-GEN's two slowest of 12 executions times that factor (the medians unchanged), so OS-OPT is
    lower at P95."""
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    d1 = json.loads((a / "campaign-report.json").read_text())
    f = b / "campaign-report.json"
    d2 = json.loads(f.read_text())
    for q, m in d2["merged"]["queries"].items():
        o = d1["merged"]["queries"].get(q) or {}
        if o.get("os_ms") is not None and m.get("os_ms") is not None:
            m["os_ms"] = o["os_ms"]
    for q, v in d2["tests"]["per_test"]["TC-SER-01"].items():
        src = ((d1["tests"]["per_test"]["TC-SER-01"].get(q) or {}).get("os") or {}).get("rounds", {}).get("1", {})
        r = ((v.get("os") or {}).get("rounds") or {}).get("1")
        if r and src.get("ms"):
            r["ms"] = _spike(list(src["ms"]), 2, spike) if spike else list(src["ms"])
    f.write_text(json.dumps(d2))
    out = tmp_path / "out"
    assert threesys.write(str(a), str(b), str(out), log=lambda s: None) == 0
    pages = {n: (out / p).read_text() for n, p in (("concise", "concise.html"), ("full", "index.html"))}
    return a, b, pages, json.loads((out / "report-3sys.json").read_text())


def _check(pages, a, b):
    return threesyscheck.check(pages, str(a / "campaign-report.json"), str(b / "campaign-report.json"))


def test_d460_no_difference_on_medians_names_the_p95_side(three_sys, tmp_path):  # noqa: F811
    a, b, pages, M = _nsys(three_sys, tmp_path, 4.0)
    P = M["pairs"]["gen_opt"]
    assert P["lo"] <= 1 <= P["hi"]                                   # no side on medians
    assert P["p95"]["lo"] > 1                                        # OS-OPT lower at P95, the whole interval
    v = P["p95"]["geo"]
    for name, page in pages.items():
        t = _text(page)
        # both cells of the pair (OS-GEN / OS-OPT and OS-OPT / OS-GEN) read the same
        assert t.count("no measurable difference on medians, which decide; at P95 lower on OS-OPT: %s" % _fx(v)) == 2, \
            name
        assert "by the median rule no measurable difference; at P95 lower on OS-OPT." in t, name
        assert "side50" not in page, name
    res = _check(pages, a, b)
    assert res["differences"] == 0, res["diffs"][:5]
    # planted: the side swapped
    bad = {n: p.replace('|mx|gen|opt|side95" data-v="opt"', '|mx|gen|opt|side95" data-v="gen"') for n, p in
           pages.items()}
    ks = {d["key"] for d in _check(bad, a, b)["diffs"]}
    assert ks == {"c|mx|gen|opt|side95", "f|mx|gen|opt|side95"}, ks
    # planted: the pair line's statement left out
    bad = {n: re.sub(r'; at P95 lower on <span class="n" data-k="[cf]\|po\|gen_opt\|side95"[^>]*>[^<]*</span>', "", p)
           for n, p in pages.items()}
    ks = {d["key"] for d in _check(bad, a, b)["diffs"]}
    assert ks == {"c|po|gen_opt|side95", "f|po|gen_opt|side95"}, ks
    # planted: the matrix cell back to the plain "no measurable difference"
    bad = {n: re.sub(r'<span class="small">no measurable difference on medians, which decide; at P95 lower on '
                     r'<span class="n" data-k="[cf]\|mx\|opt\|gen\|side95"[^>]*>[^<]*</span>:</span> '
                     r'<span class="n" data-k="[cf]\|mx\|opt\|gen\|x"[^>]*>[^<]*</span>',
                     '<span class="small">no measurable difference</span>', p) for n, p in pages.items()}
    ks = {d["key"] for d in _check(bad, a, b)["diffs"]}
    assert ks == {"%s|mx|opt|gen|%s" % (p, w) for p in "cf" for w in ("side95", "x")}, ks


def test_d460_no_difference_with_p95_interval_across_1_is_unchanged(three_sys, tmp_path):  # noqa: F811
    a, b, pages, M = _nsys(three_sys, tmp_path, None)
    P = M["pairs"]["gen_opt"]
    assert P["lo"] <= 1 <= P["hi"] and P["p95"]["lo"] <= 1 <= P["p95"]["hi"]
    for name, page in pages.items():
        t = _text(page)
        assert "side95" not in page and "side50" not in page, name
        assert "on medians, which decide" not in t and "at P95 lower on" not in t, name
        assert "by the median rule no measurable difference." in t, name
    assert _check(pages, a, b)["differences"] == 0
    # planted: a P95 side where no rule calls for one
    bad = {n: p.replace("by the median rule no measurable difference.", "by the median rule no measurable "
                        'difference; at P95 lower on <span class="n" data-k="%s|po|gen_opt|side95" data-v="opt">'
                        "OS-OPT</span>." % ("c" if n == "concise" else "f")) for n, p in pages.items()}
    ks = {d["key"] for d in _check(bad, a, b)["diffs"]}
    assert ks == {"c|po|gen_opt|side95", "f|po|gen_opt|side95"}, ks


def test_d460_matrix_names_ch_by_its_row_or_column(three_sys, tmp_path):  # noqa: F811
    """OS-GEN vs CH (job 2's own scoring, its ClickHouse): the overall median interval of job 2's document widened
    across 1, so the median rule calls no side, while every P95 ratio stays far above 1: the cells name CH, as the
    matrix names its rows and columns, and the check reads them back."""
    a, b = tmp_path / "camp-xs", tmp_path / "camp-xs-gen"
    shutil.copytree(three_sys["dirs"]["XS"], a)
    shutil.copytree(three_sys["dirs"]["XS-GEN"], b)
    f = b / "campaign-report.json"
    d2 = json.loads(f.read_text())
    d2["runs"][0]["overall"].update(lo=0.5, hi=5.0)
    f.write_text(json.dumps(d2))
    out = tmp_path / "out"
    assert threesys.write(str(a), str(b), str(out), log=lambda s: None) == 0
    pages = {n: (out / p).read_text() for n, p in (("concise", "concise.html"), ("full", "index.html"))}
    P = json.loads((out / "report-3sys.json").read_text())["pairs"]["gen_ch"]
    assert P["lo"] < 1 < P["hi"] and P["p95"]["lo"] > 1
    for name, page in pages.items():
        assert _text(page).count("no measurable difference on medians, which decide; at P95 lower on CH: %s"
                                 % _fx(P["p95"]["geo"])) == 2, name
        assert re.search(r'data-k="[cf]\|mx\|gen\|ch\|side95" data-v="ch"', page), name
    assert _check(pages, a, b)["differences"] == 0
