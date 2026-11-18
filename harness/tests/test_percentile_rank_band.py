# SPDX-License-Identifier: Apache-2.0
"""D-25: a percentile value outside 10% of the exact reference passes when it lies between the exact quantiles at
the rank band of its level. The values below are a sparse tail (p99 over about 2,000 rows, where two neighbouring
order statistics are 20% apart) and an integer metric with small values (a p95 of 5 ms, where one step is 20%)."""
from obench import answers, catalog, render, rules
from obench.backends.base import Result

Q38_EQ = {"rule": "exact_ordered", "keys": ["method", "path"], "count": "n",
          "metrics": {"n": "exact", "avg_ms": "float", "p95_ms": "percentile", "max_ms": "exact"}}
COLS = ["method", "path", "n", "avg_ms", "p95_ms", "max_ms"]


def _a(rows):
    return {"columns": list(COLS), "rows": rows}


def _row(p95, path="/api/data/"):
    return ["GET", path, 77671, 4.25, p95, 900]


def test_band_reference_texts_move_each_level_by_its_band():
    lo, hi = render.band_references("SELECT quantile(0.95)(d) AS p95, quantile(0.99)(e) AS p99, uniq(x) FROM t")
    assert lo == "SELECT quantileExact(0.94)(d) AS p95, quantileExact(0.985)(e) AS p99, uniqExact(x) FROM t"
    assert hi == "SELECT quantileExact(0.96)(d) AS p95, quantileExact(0.995)(e) AS p99, uniqExact(x) FROM t"
    assert render.band_references("SELECT uniq(x) FROM t") is None
    assert render.band_width(0.5) == 0.01 and abs(render.band_width(0.999) - 0.0005) < 1e-12


def test_integer_percentile_one_step_from_the_exact_value_passes_inside_its_band():
    ref = _a([_row(5)])
    os_, ch = _a([_row(5.36)]), _a([_row(6)])
    assert rules.compare(Q38_EQ, os_, ch, ref=ref)["outcome"] == "mismatch"          # 20% from the exact 5 ms
    ref["band"] = {"lo": _a([_row(5)]), "hi": _a([_row(6)])}
    v = rules.compare(Q38_EQ, os_, ch, ref=ref)
    assert v["outcome"] == "approx" and v["details"]["in_rank_band"] == {"os": 0, "ch": 1}


def test_a_value_outside_tolerance_and_band_still_fails():
    ref = dict(_a([_row(5)]), band={"lo": _a([_row(5)]), "hi": _a([_row(5)])})
    v = rules.compare(Q38_EQ, _a([_row(5.36)]), _a([_row(6)]), ref=ref)
    assert v["outcome"] == "mismatch" and "outside its rank band [5, 5]" in v["reason"]
    # the other columns stay exact: a different count is a mismatch whatever the band
    v = rules.compare(Q38_EQ, _a([_row(5.36)]), _a([["GET", "/api/data/", 77670, 4.25, 5, 900]]), ref=ref)
    assert v["outcome"] == "mismatch"


def test_sparse_tail_p99_inside_the_band():
    eq = {"rule": "exact_set_keys", "keys": ["hour"], "count": "n", "metrics": {"n": "exact", "p99": "percentile"}}
    c = ["hour", "p99", "n"]
    ref = {"columns": c, "rows": [["2026-01-04 20:00:00", 63605732, 1984]],
           "band": {"lo": {"columns": c, "rows": [["2026-01-04 20:00:00", 52261011, 1984]]},
                    "hi": {"columns": c, "rows": [["2026-01-04 20:00:00", 64102511, 1984]]}}}
    v = rules.compare(eq, {"columns": c, "rows": [["2026-01-04 20:00:00", 59575532.9, 1984]]},
                      {"columns": c, "rows": [["2026-01-04 20:00:00", 54187602.48, 1984]]}, ref=ref)
    assert v["outcome"] == "approx"
    ref.pop("band")
    assert rules.compare(eq, {"columns": c, "rows": [["2026-01-04 20:00:00", 59575532.9, 1984]]},
                         {"columns": c, "rows": [["2026-01-04 20:00:00", 54187602.48, 1984]]},
                         ref=ref)["outcome"] == "mismatch"


class _Be:
    def __init__(self, answer):
        self.answer, self.texts = answer, []

    def execute(self, text, timeout_s=None, query_id=None, capture=True):
        self.texts.append(text)
        a = self.answer(text)
        return Result("ok", 0, 1, columns=a["columns"], rows=a["rows"], n_rows=len(a["rows"]))


def test_the_checker_runs_the_band_references_and_records_them(monkeypatch):
    q = catalog.default().queries["Q38"]
    monkeypatch.setattr(render, "render", lambda q, s, lang, lit: q.text("ch", "chsql") if s == "ch" else "ppl")

    def ch_answer(t):
        if "quantileExact(0.94)" in t:
            return _a([_row(5)])
        if "quantileExact(0.96)" in t:
            return _a([_row(6)])
        return _a([_row(5)]) if "quantileExact(0.95)" in t else _a([_row(6)])
    ch, os_ = _Be(ch_answer), _Be(lambda t: _a([_row(5.36)]))
    entry, ans = answers.check(q, os_, ch, {"t0": "a", "t1": "b"}, "u", 0, 10.0, 10000, [0])
    assert entry["outcome"] == "approx", entry
    assert ans["ref"]["band"]["hi"]["rows"][0][4] == 6
    assert sum("quantileExact(0.9" in t for t in ch.texts) == 3
