# SPDX-License-Identifier: Apache-2.0
"""D-325: the Improved-vs-original ratio beside the stack-to-stack spread (ClickHouse B/A, OpenSearch A/A)."""
import json

from obench.report import stackspread


def doc(qs):
    return {"merged": {"queries": {q: {"os_ms": o, "ch_ms": c, "geomean": o / c} for q, (o, c) in qs.items()}}}


def test_rows_spread_and_verdict(tmp_path):
    orig = doc({"Q1": (100.0, 10.0), "Q2": (100.0, 10.0), "Q3": (50.0, 20.0)})
    imp = doc({"Q1": (50.0, 11.0), "Q2": (105.0, 9.0), "Q3": (60.0, 20.0)})
    aa = doc({"Q1": (102.0, 10.0), "Q2": (90.0, 10.0), "Q3": (50.0, 20.0)})
    rs = {r["q"]: r for r in stackspread.rows(orig, imp, aa)}
    assert round(rs["Q1"]["ratio"], 3) == 0.5 and round(rs["Q1"]["ch_spread"], 3) == 1.1
    assert rs["Q1"]["verdict"] == "outside the spread"
    assert round(rs["Q2"]["spread"], 3) == round(1 / 0.9, 3) and rs["Q2"]["verdict"] == "within the spread"
    assert rs["Q3"]["verdict"] == "outside the spread"          # 1.2 against a spread of 1.0
    s = stackspread.summary(list(rs.values()))
    assert s["n"] == 3 and s["outside"] == 2 and s["within"] == 1
    for concise in (False, True):
        h = stackspread.html(list(rs.values()), concise)
        assert "Stack-to-stack spread (D-325)" in h and "ClickHouse spread B/A" in h and "outside the spread" in h
    for n, d in (("o", orig), ("i", imp)):
        (tmp_path / n).mkdir()
        (tmp_path / n / "campaign-report.json").write_text(json.dumps(d))
    assert stackspread.main(["--orig", str(tmp_path / "o"), "--imp", str(tmp_path / "i"), "--out",
                             str(tmp_path / "out")]) == 0
    j = json.loads((tmp_path / "out" / "stackspread.json").read_text())
    assert j["summary"]["n"] == 3 and (tmp_path / "out" / "concise.html").exists()
    assert all(r["os_aa"] is None for r in j["rows"])           # no A/A given: ClickHouse spread only
