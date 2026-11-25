# SPDX-License-Identifier: Apache-2.0
"""Answer-equivalence rules (docs/workloads.md section 3). Pure functions: no I/O.

An answer is {"columns": [names], "rows": [[values]]}. compare() returns a verdict
{"outcome": "match" | "approx" | "mismatch" | "error", "rule": .., "reason": .., "details": {..}}.
"approx" means every exact part matched and every approximate metric is within its tolerance of the exact reference.

Inputs besides the two answers:
  ref   the exact reference answer (ClickHouse with quantileExact/uniqExact), needed by percentile/distinct metrics;
        its optional "band" {"lo": answer, "hi": answer} holds the exact quantiles at the rank band of each
        percentile level (obench.render.band_references), which a percentile value may also lie inside
  pred  row checks for any_n/sorted_prefix, computed by obench.answers: {"count": number of rows matching the query
        predicate, "fetched": {"os": answer, "ch": answer}} where fetched holds the ClickHouse rows for the row keys
        each engine returned (empty when the key is not projected)
"""
from __future__ import annotations

import calendar
import math
import re
import time

PCT_TOL, PCT_MIN_N, DISTINCT_TOL, FLOAT_REL = 0.10, 1000, 0.02, 1e-9
TS = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]00:?00)?$")
INT = re.compile(r"^-?(0|[1-9]\d*)$")
FLT = re.compile(r"^-?\d+\.\d+([eE][-+]?\d+)?$")
RULES = ("exact", "exact_set", "exact_ordered", "exact_set_keys", "topn_by_approx_metric", "topn_ties",
         "sorted_prefix", "any_n", "float_abs", "float", "percentile", "distinct")
METRIC_RULES = ("exact", "float", "percentile", "distinct", "float_abs")


# ------------------------------------------------------------------ normalisation
def norm(v):
    """Timestamps -> epoch milliseconds; numeric strings -> numbers; bools -> ints. Same rules on both engines."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float) and v.is_integer() and abs(v) < 2**53:
        return int(v)
    if isinstance(v, str):
        m = TS.match(v)
        if m:
            secs = calendar.timegm(time.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S"))
            frac = float(m.group(3)) if m.group(3) else 0.0
            return secs * 1000 + int(round(frac * 1000))
        if INT.match(v) and len(v) < 19:
            return int(v)
        if FLT.match(v):
            f = float(v)
            return int(f) if f.is_integer() and abs(f) < 2**53 else f
    return v


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def eq_val(a, b, rel=FLOAT_REL):
    a, b = norm(a), norm(b)
    if is_num(a) and is_num(b):
        if isinstance(a, int) and isinstance(b, int):
            return a == b
        if math.isnan(a) or math.isnan(b):
            return math.isnan(a) and math.isnan(b)
        return abs(a - b) <= rel * max(abs(a), abs(b)) or abs(a - b) < 1e-12
    return a == b


def rel_err(v, ref):
    v, ref = norm(v), norm(ref)
    if not (is_num(v) and is_num(ref)):
        return math.inf if v != ref else 0.0
    if ref == 0:
        return 0.0 if v == 0 else math.inf
    return abs(v - ref) / abs(ref)


def _canon(v):
    v = norm(v)
    if isinstance(v, float):
        return ("n", float("%.6g" % v))
    if isinstance(v, int):
        return ("n", float(v))
    return ("s", "" if v is None else str(v)) if not isinstance(v, (list, dict)) else ("s", repr(v))


def align(a: dict, b: dict):
    """Rows of b reordered to a's column order. Returns (columns, rows_a, rows_b) or raises ValueError."""
    ca, cb = list(a.get("columns") or []), list(b.get("columns") or [])
    if set(ca) != set(cb) and (not a.get("rows") or not b.get("rows")):
        # an empty PPL answer cannot expand object columns into dotted names; with no rows on one side the
        # column names carry no information, so the rule decides on the row counts
        if not a.get("rows"):
            return cb, [], [list(r) for r in (b.get("rows") or [])]
        return ca, [list(r) for r in (a.get("rows") or [])], []
    if set(ca) != set(cb):
        raise ValueError("columns differ: only os %s, only ch %s" % (sorted(set(ca) - set(cb)), sorted(set(cb) - set(ca))))
    idx = [cb.index(c) for c in ca]
    rb = [[r[i] for i in idx] for r in (b.get("rows") or [])]
    return ca, [list(r) for r in (a.get("rows") or [])], rb


def _project(cols, rows, names):
    ix = [cols.index(n) for n in names]
    return [tuple(r[i] for i in ix) for r in rows]


def _rows_equal(ra, rb):
    return len(ra) == len(rb) and all(len(x) == len(y) and all(eq_val(p, q) for p, q in zip(x, y)) for x, y in zip(ra, rb))


def _multiset_equal(ra, rb):
    key = lambda r: tuple(_canon(v) for v in r)
    return _rows_equal(sorted(ra, key=key), sorted(rb, key=key))


def verdict(outcome, rule, reason="", **details):
    return {"outcome": outcome, "rule": rule, "reason": reason, "details": details}


# ------------------------------------------------------------------ metric comparison against the reference
def in_band(v, band) -> bool:
    """A value inside the exact quantiles at the rank band of its level (lo <= v <= hi); False without a band."""
    if not band or band[0] is None or band[1] is None:
        return False
    v, lo, hi = norm(v), norm(band[0]), norm(band[1])
    return is_num(v) and is_num(lo) and is_num(hi) and min(lo, hi) <= v <= max(lo, hi)


def _abs_tol(tol):
    """The stated tolerance of a float_abs metric, 0 included; 0.01 when none is stated."""
    return 0.01 if tol is None else tol


def _within_abs(vo, vc, tol) -> bool:
    """Two NULLs agree; one NULL differs; numbers agree within the tolerance."""
    a, b = norm(vo), norm(vc)
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= _abs_tol(tol) + 1e-12


def _metric_check(mrule, name, vo, vc, vr, n, details, tol=None, band=None):
    """Returns None if fine, else a reason. Records approximate errors in details. band: the exact quantiles at the
    rank band of a percentile's level (lo, hi); a value outside the relative tolerance that lies inside it passes
    (D-25)."""
    if mrule == "exact":
        return None if eq_val(vo, vc) else "%s differs: %r vs %r" % (name, vo, vc)
    if mrule == "float":
        return None if eq_val(vo, vc, FLOAT_REL) else "%s differs beyond 1e-9: %r vs %r" % (name, vo, vc)
    if mrule == "float_abs":
        return None if _within_abs(vo, vc, tol) else "%s differs beyond %s: %r vs %r" % (name, _abs_tol(tol), vo, vc)
    if mrule in ("percentile", "distinct"):
        if vr is None:
            # G-02 (D-25): a group with no non-NULL input has a NULL exact value; only NULL on both engines matches it
            if vo is None and vc is None:
                details["null_metrics"] = details.get("null_metrics", 0) + 1
                return None
            return "%s is NULL in the exact reference: os %r, ch %r" % (name, vo, vc)
        lim = PCT_TOL if mrule == "percentile" else DISTINCT_TOL
        if mrule == "percentile" and n is not None and norm(n) < PCT_MIN_N:
            details.setdefault("not_compared_small_groups", 0)
            details["not_compared_small_groups"] += 1
            return None
        eo, ec = rel_err(vo, vr), rel_err(vc, vr)
        w = details.setdefault("worst_rel_err", {"os": 0.0, "ch": 0.0, "metric": mrule})
        w["os"], w["ch"] = max(w["os"], eo), max(w["ch"], ec)
        if mrule == "percentile" and band is not None:
            for side, e, v in (("os", eo, vo), ("ch", ec, vc)):
                if e > lim and in_band(v, band):
                    details.setdefault("in_rank_band", {"os": 0, "ch": 0})[side] += 1
            ok_o, ok_c = eo <= lim or in_band(vo, band), ec <= lim or in_band(vc, band)
            if not (ok_o and ok_c):
                return ("%s outside %.0f%% of the exact reference and outside its rank band [%r, %r]: os %.4f, "
                        "ch %.4f" % (name, lim * 100, band[0], band[1], eo, ec))
            return None
        if eo > lim or ec > lim:
            return "%s outside %.0f%% of the exact reference: os %.4f, ch %.4f" % (name, lim * 100, eo, ec)
        return None
    return "unknown metric rule %r" % mrule


def _keyed(cols, rows, keys):
    out = {}
    ki = [cols.index(k) for k in keys]
    for r in rows:
        out.setdefault(tuple(_canon(r[i]) for i in ki), []).append(r)
    return out


def _order_within_tol(cols, ro, rc, keys, metrics, tol) -> bool:
    """True when a group-order difference comes from float_abs metrics that differ within the tolerance (Q13 sorts by
    the rounded apdex, then by service_name): each answer is sorted by its own float_abs metrics, then keys, in one
    direction, and at every position where the keys differ the two rows agree on those metrics."""
    fa = [cols.index(m) for m, r in metrics.items() if r == "float_abs"]
    if not fa:
        return False
    ki = [cols.index(k) for k in keys]
    # without this, an answer reversed within the tolerance band, or two equal values out of key order, would pass
    do, dc = (_directions([tuple(_canon(r[i]) for i in fa + ki) for r in rows]) for rows in (ro, rc))
    if not do & dc:
        return False
    for x, y in zip(ro, rc):
        if [_canon(x[i]) for i in ki] != [_canon(y[i]) for i in ki] and \
                not all(_within_abs(x[i], y[i], tol) for i in fa):
            return False
    return True


def _compare_keyed(rule, cols, ro, rc, keys, metrics, ref, count_col, ordered=False, tol=None):
    details = {}
    for k in list(keys) + list(metrics) + ([count_col] if count_col else []):
        if k not in cols:
            return verdict("mismatch", rule, "column %r missing" % k)
    others = [c for c in cols if c not in keys and c not in metrics]
    ko, kc = _keyed(cols, ro, keys), _keyed(cols, rc, keys)
    if any(len(v) > 1 for v in list(ko.values()) + list(kc.values())):
        return verdict("mismatch", rule, "duplicate group keys")
    if set(ko) != set(kc):
        return verdict("mismatch", rule, "group keys differ", only_os=len(set(ko) - set(kc)), only_ch=len(set(kc) - set(ko)))
    if ordered:
        so = [tuple(_canon(r[cols.index(k)]) for k in keys) for r in ro]
        sc = [tuple(_canon(r[cols.index(k)]) for k in keys) for r in rc]
        if so != sc:
            if not _order_within_tol(cols, ro, rc, keys, metrics, tol):
                return verdict("mismatch", rule, "group order differs")
            details["order_within_tolerance"] = sum(1 for x, y in zip(so, sc) if x != y)
    kr = None
    approx_used = any(m in ("percentile", "distinct") for m in metrics.values())
    if approx_used:
        if ref is None:
            return verdict("error", rule, "approximate metrics need the exact reference")
        rcols = list(ref.get("columns") or [])
        if not set(keys) <= set(rcols):
            return verdict("error", rule, "reference lacks key columns")
        kr = _keyed(rcols, ref.get("rows") or [], keys)
    kb = {}
    for side, ba in (((ref or {}).get("band") or {}).items()):
        bcols = list((ba or {}).get("columns") or [])
        if ba and set(keys) <= set(bcols):
            kb[side] = (bcols, _keyed(bcols, ba.get("rows") or [], keys))
    for key, (row_o,) in ko.items():
        row_c = kc[key][0]
        for c in others:
            i = cols.index(c)
            if not eq_val(row_o[i], row_c[i]):
                return verdict("mismatch", rule, "column %s differs for %s" % (c, key))
        n = row_c[cols.index(count_col)] if count_col else None
        for m, mrule in metrics.items():
            i = cols.index(m)
            vr = None
            if kr is not None and mrule in ("percentile", "distinct"):
                rr = kr.get(key)
                if not rr or m not in ref["columns"]:
                    return verdict("mismatch", rule, "%s: no exact reference row for %s" % (m, key), **details)
                vr = rr[0][list(ref["columns"]).index(m)]
            band = None
            if mrule == "percentile" and "lo" in kb and "hi" in kb:
                band = tuple((kb[s][1].get(key) or [[None] * len(kb[s][0])])[0][kb[s][0].index(m)]
                             if m in kb[s][0] else None for s in ("lo", "hi"))
            why = _metric_check(mrule, m, row_o[i], row_c[i], vr, n, details, tol, band)
            if why:
                return verdict("mismatch", rule, why, **details)
    return verdict("approx" if approx_used else "match", rule, "", groups=len(ko), **details)


# ------------------------------------------------------------------ rules
def select_columns(ans: dict | None, names) -> dict | None:
    """`columns` in the equivalence (D-104): the answer limited to those fields, before the columns are aligned (a
    query that returns every field, attribute maps included, is compared on its scalar fields). A field missing from
    the answer raises ValueError."""
    if ans is None or not names:
        return ans
    cols = list(ans.get("columns") or [])
    if not ans.get("rows"):
        return {"columns": [c for c in names if c in cols] or list(names), "rows": []}
    miss = [c for c in names if c not in cols]
    if miss:
        raise ValueError("compared fields missing: %s" % miss)
    ix = [cols.index(c) for c in names]
    return {"columns": list(names), "rows": [[r[i] for i in ix] for r in ans.get("rows") or []]}


def compare(eq: dict, a_os: dict, a_ch: dict, ref: dict | None = None, pred: dict | None = None) -> dict:
    rule = (eq or {}).get("rule", "exact")
    try:
        sel = (eq or {}).get("columns")
        a_os, a_ch, ref = select_columns(a_os, sel), select_columns(a_ch, sel), select_columns(ref, sel)
        cols, ro, rc = align(a_os, a_ch)
    except ValueError as e:
        return verdict("mismatch", rule, str(e))
    fn = _DISPATCH.get(rule)
    if fn is None:
        return verdict("error", rule, "unknown rule %r" % rule)
    try:
        return fn(eq, cols, ro, rc, ref, pred or {})
    except Exception as e:  # a malformed answer is a mismatch with a reason, never a crash of the run
        return verdict("error", rule, "%s: %s" % (type(e).__name__, e))


def _exact(eq, cols, ro, rc, ref, pred):
    ok = _multiset_equal(ro, rc)
    return verdict("match" if ok else "mismatch", "exact", "" if ok else "values differ", rows=len(ro))


def _exact_set(eq, cols, ro, rc, ref, pred):
    if len(ro) != len(rc):
        return verdict("mismatch", "exact_set", "row counts differ: %d vs %d" % (len(ro), len(rc)))
    ok = _multiset_equal(ro, rc)
    return verdict("match" if ok else "mismatch", "exact_set", "" if ok else "row multisets differ", rows=len(ro))


def _exact_ordered(eq, cols, ro, rc, ref, pred):
    if eq.get("metrics"):
        keys = list(eq.get("keys") or [c for c in cols if c not in eq["metrics"]])
        tol = eq.get("tolerance")  # a number: the bound of its float_abs metrics (Q13: apdex rounded to 4 decimals)
        return _compare_keyed("exact_ordered", cols, ro, rc, keys, dict(eq["metrics"]), ref, eq.get("count"), ordered=True,
                              tol=tol if isinstance(tol, (int, float)) else None)
    if len(ro) != len(rc):
        return verdict("mismatch", "exact_ordered", "row counts differ: %d vs %d" % (len(ro), len(rc)))
    for i, (x, y) in enumerate(zip(ro, rc)):
        if not _rows_equal([x], [y]):
            return verdict("mismatch", "exact_ordered", "row %d differs" % i)
    return verdict("match", "exact_ordered", "", rows=len(ro))


def _exact_set_keys(eq, cols, ro, rc, ref, pred):
    metrics = dict(eq.get("metrics") or {})
    keys = list(eq.get("keys") or [c for c in cols if c not in metrics])
    if len(ro) != len(rc):
        return verdict("mismatch", "exact_set_keys", "row counts differ: %d vs %d" % (len(ro), len(rc)))
    tol = eq.get("tolerance")      # a number: the bound of its float_abs metrics (Q41: rates rounded to 4 decimals)
    return _compare_keyed("exact_set_keys", cols, ro, rc, keys, metrics, ref, eq.get("count"),
                          tol=tol if isinstance(tol, (int, float)) else None)


def _distinct(eq, cols, ro, rc, ref, pred):
    keys = [eq["key"]] if eq.get("key") else []
    metrics = {c: "distinct" for c in cols if c not in keys}
    if len(ro) != len(rc):
        return verdict("mismatch", "distinct", "row counts differ: %d vs %d" % (len(ro), len(rc)))
    return _compare_keyed("distinct", cols, ro, rc, keys, metrics, ref, None)


def _float_abs(eq, cols, ro, rc, ref, pred):
    tol = float(eq.get("tolerance", 0.01))
    if len(ro) != len(rc):
        return verdict("mismatch", "float_abs", "row counts differ")
    key = lambda r: tuple(_canon(v) if not is_num(norm(v)) else ("n", 0.0) for v in r)
    worst = 0.0
    for x, y in zip(sorted(ro, key=key), sorted(rc, key=key)):
        for p, q in zip(x, y):
            p, q = norm(p), norm(q)
            if is_num(p) and is_num(q):
                worst = max(worst, abs(p - q))
                if abs(p - q) > tol + 1e-12:
                    return verdict("mismatch", "float_abs", "difference %.6g > %.6g" % (abs(p - q), tol))
            elif p != q:
                return verdict("mismatch", "float_abs", "non-numeric value differs")
    return verdict("match", "float_abs", "", worst_abs=worst)


def _direction(vals):
    nums = [norm(v) for v in vals]
    if all(nums[i] >= nums[i + 1] for i in range(len(nums) - 1)):
        return "desc"
    if all(nums[i] <= nums[i + 1] for i in range(len(nums) - 1)):
        return "asc"
    return None


def _directions(vals) -> set:
    """Directions ("asc", "desc") a sequence of values or tuples is sorted in: both if constant, none if unsorted."""
    nums = [norm(v) for v in vals]
    pairs = list(zip(nums, nums[1:]))
    return {d for d, ok in (("desc", all(a >= b for a, b in pairs)), ("asc", all(a <= b for a, b in pairs))) if ok}


TOPN_MIN_RECALL = 0.8
TOPN_MAX_REL_ERR = 0.2


def _topn_error(cols, ro, rc, k):
    """Measured error of an OS-OPT top-N against the exact CH answer: recall of the CH entries (rows compared without
    the ranking value), the OS-OPT entries the exact answer lacks, and the largest relative difference of the ranking
    value over the entries both return."""
    i = cols.index(k)
    key = lambda r: tuple(_canon(v) for j, v in enumerate(r) if j != i)
    mo = {key(r): norm(r[i]) for r in ro}
    mc = {key(r): norm(r[i]) for r in rc}
    common = set(mo) & set(mc)
    recall = len(common) / len(mc) if mc else 1.0
    errs = [rel_err(mo[x], mc[x]) for x in common if is_num(mo[x]) and is_num(mc[x])]
    return {"recall": round(recall, 4), "max_rel_err": round(max(errs), 6) if errs else 0.0,
            "os_only": len(set(mo) - set(mc)), "os_rows": len(ro), "ch_rows": len(rc)}


def _ts_key(v) -> str:
    """A timestamp as a comparable string (ISO or space separated, with or without fraction and zone)."""
    s = str(v).strip().replace("T", " ").rstrip("Z")
    s = s.split("+")[0]
    head, _, frac = s.partition(".")
    return head + "." + (frac + "000000")[:6]


def _project_compare(eq, cols, ro, rc):
    """`compare` (a column list in the equivalence): the rows are compared on those columns only (a top-N of groups
    with a free sample row: the group column and the ranking key), after the sample-row check: with `sample_time`,
    every row's timestamp lies inside [`sample_t0`, `sample_t1`] (the query's window). -> (cols, ro, rc, reason)."""
    cmp_ = eq.get("compare")
    if not cmp_:
        return cols, ro, rc, None
    miss = [c for c in cmp_ if c not in cols]
    if miss:
        return cols, ro, rc, "compared columns missing: %s" % miss
    tc = eq.get("sample_time")
    if tc and tc in cols:                  # an answer without the sample row's columns has no sample row to check
        j = cols.index(tc)
        lo, hi = _ts_key(eq.get("sample_t0")), _ts_key(eq.get("sample_t1"))
        for name, rows in (("os", ro), ("ch", rc)):
            bad = [r[j] for r in rows if r[j] is None or not lo <= _ts_key(r[j]) <= hi]
            if bad:
                return cols, ro, rc, "%s: a sample row lies outside the window (%s)" % (name, bad[0])
    ix = [cols.index(c) for c in cmp_]
    return list(cmp_), [[r[i] for i in ix] for r in ro], [[r[i] for i in ix] for r in rc], None


def _topn_ties(eq, cols, ro, rc, ref, pred):
    cols, ro, rc, why = _project_compare(eq, cols, ro, rc)
    if why:
        return verdict("mismatch", "topn_ties", why)
    v = _topn_ties_exact(eq, cols, ro, rc, ref, pred)
    k = eq.get("key")
    # only a different selection (cut-off or rows above it) can come from the approximation; a missing column,
    # a different row count or an unsorted answer stays a mismatch
    if v["outcome"] != "mismatch" or not v["reason"].startswith(("cut-off values differ", "rows above the cut-off")):
        return v
    # the service's distributed top-N oversampling is not exact; compare with the exact CH answer and report the
    # measured error (approx) unless the answers are too far apart to be the same query
    err = _topn_error(cols, ro, rc, k)
    if err["recall"] >= TOPN_MIN_RECALL and err["max_rel_err"] <= TOPN_MAX_REL_ERR:
        return verdict("approx", "topn_ties", "OS-OPT top-N differs from the exact answer: " + v["reason"],
                       topn_error=err, exact_reason=v["reason"])
    v["details"]["topn_error"] = err
    return v


def _topn_ties_exact(eq, cols, ro, rc, ref, pred):
    k = eq.get("key")
    if k not in cols:
        return verdict("mismatch", "topn_ties", "ranking column %r missing" % k)
    if len(ro) != len(rc):
        return verdict("mismatch", "topn_ties", "row counts differ: %d vs %d" % (len(ro), len(rc)))
    if not ro:
        return verdict("match", "topn_ties", "", rows=0)
    i = cols.index(k)
    do, dc = _directions([r[i] for r in ro]), _directions([r[i] for r in rc])
    if not do or not dc:
        return verdict("mismatch", "topn_ties", "rows are not sorted by %s" % k)
    if not do & dc:
        # D-32 approximates the selection, not the order: the same rows in reverse are a wrong answer
        return verdict("mismatch", "topn_ties", "OS-OPT rows do not follow the ClickHouse direction (%s)" % min(dc))
    co, cc = norm(ro[-1][i]), norm(rc[-1][i])
    if not eq_val(co, cc):
        return verdict("mismatch", "topn_ties", "cut-off values differ: %r vs %r" % (co, cc))
    above_o = [r for r in ro if not eq_val(r[i], co)]
    above_c = [r for r in rc if not eq_val(r[i], cc)]
    if not _multiset_equal(above_o, above_c):
        return verdict("mismatch", "topn_ties", "rows above the cut-off differ")
    tied = len(ro) - len(above_o)
    return verdict("match", "topn_ties", "", rows=len(ro), tied_at_cutoff=tied,
                   tied_rows_identical=_multiset_equal(ro, rc))


def _topn_approx(eq, cols, ro, rc, ref, pred):
    m, cnt = eq.get("metric", "p99"), eq.get("count")
    if ref is None:
        return verdict("error", "topn_by_approx_metric", "needs the exact reference")
    rcols = list(ref.get("columns") or [])
    keys = [c for c in cols if c not in (m, cnt)]
    kr = _keyed(rcols, ref.get("rows") or [], keys)
    mi = rcols.index(m)
    n_top = max(len(ro), len(rc))
    ranked = sorted(kr.items(), key=lambda kv: -norm(kv[1][0][mi]))[:n_top]
    if not ranked:
        return verdict("match" if not ro and not rc else "mismatch", "topn_by_approx_metric", "empty reference")
    top = {k for k, _ in ranked}
    cutoff = norm(ranked[-1][1][0][mi])
    ko, kc = _keyed(cols, ro, keys), _keyed(cols, rc, keys)
    details = {"cutoff": cutoff}
    for name, ka in (("os", ko), ("ch", kc)):
        for key in set(ka) ^ top:
            rr = kr.get(key)
            v = norm(rr[0][mi] if rr else ka[key][0][cols.index(m)])
            if cutoff and abs(v - cutoff) / abs(cutoff) > PCT_TOL:
                return verdict("mismatch", "topn_by_approx_metric",
                               "%s item set differs beyond the tolerance band at the cut-off" % name)
    for key in set(ko) & set(kc):
        vo, vc = ko[key][0][cols.index(m)], kc[key][0][cols.index(m)]
        vr = kr[key][0][mi] if key in kr else None
        n = kc[key][0][cols.index(cnt)] if cnt in cols else None
        if cnt in cols and not eq_val(ko[key][0][cols.index(cnt)], n):
            return verdict("mismatch", "topn_by_approx_metric", "count differs for %s" % (key,))
        if vr is not None:
            why = _metric_check("percentile", m, vo, vc, vr, n, details)
            if why:
                return verdict("mismatch", "topn_by_approx_metric", why, **details)
    return verdict("approx", "topn_by_approx_metric", "", items=len(ko), **details)


def row_key_columns(cols) -> list:
    """Columns that identify a returned row in the load: row_id, else (@timestamp, body), else (timestamp,
    request_id) (D-308: a W2 row; the request id is unique per row)."""
    if "row_id" in cols:
        return ["row_id"]
    if "@timestamp" in cols and "body" in cols:
        return ["@timestamp", "body"]
    if "timestamp" in cols and "request_id" in cols:
        return ["timestamp", "request_id"]
    return []


def _fetched_check(name, cols, rows, fetched):
    """Every returned row exists in the load, satisfies the predicate and carries the same values (extracted fields
    included) as ClickHouse computes for that row."""
    kc = row_key_columns(cols)
    if not rows:
        return None, None              # nothing returned (an empty window): no row to check
    if not kc:
        return None, "no row key projected; rows not checked"
    if fetched is None:
        return "%s: rows were not fetched for the predicate check" % name, None
    fcols = list(fetched.get("columns") or [])
    if not set(kc) <= set(fcols):
        return "%s: fetched rows lack the key columns" % name, None
    fk = _keyed(fcols, fetched.get("rows") or [], kc)
    common = [c for c in cols if c in fcols]
    for r in rows:
        key = tuple(_canon(r[cols.index(k)]) for k in kc)
        hit = fk.get(key)
        if not hit:
            return "%s: a returned row does not satisfy the predicate (key %s)" % (name, key), None
        if not any(all(eq_val(r[cols.index(c)], h[fcols.index(c)]) for c in common) for h in hit):
            return "%s: a returned row differs from its exact values" % name, None
    return None, None


def _any_n(eq, cols, ro, rc, ref, pred):
    n = int(eq.get("n", 100))
    details = {}
    total = pred.get("count")
    if total is None:
        return verdict("error", "any_n", "predicate row count missing")
    want = min(n, int(total))
    if len(ro) != want or len(rc) != want:
        return verdict("mismatch", "any_n", "row counts %d/%d, expected min(n, matches) = %d" % (len(ro), len(rc), want))
    for name, rows in (("os", ro), ("ch", rc)):
        # a repeated row passes every per-row check; only row_id is unique in the load, (@timestamp, body) is not
        if "row_id" in cols and any(len(v) > 1 for v in _keyed(cols, rows, ["row_id"]).values()):
            return verdict("mismatch", "any_n", "%s returned the same row twice" % name)
    dk = eq.get("distinct")
    if dk:
        if dk not in cols:
            return verdict("mismatch", "any_n", "distinct column %r missing" % dk)
        i = cols.index(dk)
        for name, rows in (("os", ro), ("ch", rc)):
            vals = [_canon(r[i]) for r in rows]
            if len(set(vals)) != len(vals):
                return verdict("mismatch", "any_n", "%s returned duplicate %s values" % (name, dk))
    why = window_check(eq, cols, (("os", ro), ("ch", rc)))
    if why:
        return verdict("mismatch", "any_n", why)
    for name, rows in (("os", ro), ("ch", rc)):
        why, note = _fetched_check(name, cols, rows, (pred.get("fetched") or {}).get(name))
        if why:
            return verdict("mismatch", "any_n", why)
        if note:
            details["note"] = note
    return verdict("match", "any_n", "", rows=want, matches=int(total), **details)


def window_check(eq, cols, answers) -> str | None:
    """D-180: with `window_column`, `window_start` and `window_end` in the rule (the start and end resolved from the
    execution's literals), every returned value of that column must lie in [start, end), compared as epoch ms. ->
    the first failure as text, or None. A rule without them checks nothing here."""
    c = eq.get("window_column")
    if not c:
        return None
    lo, hi = norm(eq.get("window_start")), norm(eq.get("window_end"))
    if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
        return "window bounds %r .. %r are not timestamps" % (eq.get("window_start"), eq.get("window_end"))
    if c not in cols:
        return "window column %r missing" % c
    i = cols.index(c)
    for name, rows in answers:
        for r in rows:
            v = norm(r[i])
            if not isinstance(v, (int, float)) or not lo <= v < hi:
                return "%s returned %s = %r outside the window %s .. %s" % (name, c, r[i], eq.get("window_start"),
                                                                           eq.get("window_end"))
    return None


def _sorted_prefix(eq, cols, ro, rc, ref, pred):
    k = eq.get("key")
    n = int(eq.get("n", 50))
    if k not in cols:
        return verdict("mismatch", "sorted_prefix", "sort column %r missing" % k)
    total = pred.get("count")
    if total is None:              # as in any_n: without the count, the same short answer on both engines passes
        return verdict("error", "sorted_prefix", "predicate row count missing")
    want = min(n, int(total))
    if len(ro) != len(rc) or len(ro) != want:
        return verdict("mismatch", "sorted_prefix", "row counts %d/%d, expected %s" % (len(ro), len(rc), want))
    i = cols.index(k)
    so, sc = [_canon(r[i]) for r in ro], [_canon(r[i]) for r in rc]
    if so != sc:
        return verdict("mismatch", "sorted_prefix", "sequences of %s differ" % k)
    if _direction([r[i] for r in rc]) is None and len(rc) > 1:
        return verdict("mismatch", "sorted_prefix", "rows are not sorted by %s" % k)
    details = {}
    # every row but the last tied group must be the same set of rows, group by group
    last = so[-1] if so else None
    go, gc = {}, {}
    for r, s in zip(ro, so):
        if s != last:
            go.setdefault(s, []).append(r)
    for r, s in zip(rc, sc):
        if s != last:
            gc.setdefault(s, []).append(r)
    for s in go:
        if not _multiset_equal(go[s], gc.get(s, [])):
            return verdict("mismatch", "sorted_prefix", "rows with %s = %s differ" % (k, s[1]))
    for name, rows in (("os", ro), ("ch", rc)):
        why, note = _fetched_check(name, cols, rows, (pred.get("fetched") or {}).get(name))
        if why:
            return verdict("mismatch", "sorted_prefix", why)
        if note:
            details["note"] = note
    return verdict("match", "sorted_prefix", "", rows=len(ro), **details)


_DISPATCH = {"exact": _exact, "exact_set": _exact_set, "exact_ordered": _exact_ordered,
             "exact_set_keys": _exact_set_keys, "distinct": _distinct, "float_abs": _float_abs,
             "topn_ties": _topn_ties, "topn_by_approx_metric": _topn_approx, "any_n": _any_n,
             "sorted_prefix": _sorted_prefix,
             "float": lambda eq, c, a, b, r, p: (verdict("match", "float") if _multiset_equal(a, b) else
                                                  verdict("mismatch", "float", "values differ beyond 1e-9"))}


def rules_used(eq: dict) -> list:
    out = [eq.get("rule", "exact")] + list((eq.get("metrics") or {}).values())
    if eq.get("tolerance") == "percentile":
        out.append("percentile")
    return list(dict.fromkeys(out))
