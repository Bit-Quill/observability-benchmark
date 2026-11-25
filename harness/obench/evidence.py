# SPDX-License-Identifier: Apache-2.0
"""Answer evidence (D-121): what the answer check of one literal set compared, cell by cell.

record() takes the same inputs as obench.rules.compare (the equivalence, both answers, the exact reference and the
row checks) and describes the comparison instead of only judging it:

  columns, compared   the aligned columns, and the ones the rule compares (`columns` / `compare` in the catalog)
  pairing             how a row of one answer is matched to a row of the other: by the rule's key columns, by
                      position (ordered rules) or after sorting both answers (set rules)
  per_column          per compared column: cells identical, within the stated tolerance, different, or free (the
                      rule lets the engines return different rows there: ties at a cut-off, any_n rows); the largest
                      absolute difference; the largest relative error of each engine against the exact reference
  differing           the first rows that differ (or have no counterpart), with the columns that differ
  sample              the first rows of each answer with a class per cell (only when keep > 0)
  hash                a digest of each answer (rows in order for ordered rules, sorted otherwise), used to check that
                      the same literal set gives the same answer in every round

It never changes a verdict: the outcome stays the one rules.compare returned. The TC-VAL units store the record (no
sample rows) in validation.json; the reports rebuild it from the saved answers, so archived runs get it too.
"""
from __future__ import annotations

import hashlib
import json

from . import rules

ORDERED = ("exact_ordered", "sorted_prefix", "topn_ties")
KEYED = ("exact_set_keys", "distinct", "topn_by_approx_metric")
CELL_MAX = 120
DIFF_ROWS = 5
SAME, WITHIN, DIFF, FREE, NONE = "=", "~", "!", "*", ""


def short(v, n: int = CELL_MAX):
    """A cell for display: strings and nested values cut to n characters."""
    if isinstance(v, (list, dict)):
        v = json.dumps(v, default=str, sort_keys=True)
    if isinstance(v, str) and len(v) > n:
        return v[:n - 1] + "\u2026"
    return v


def _row(r):
    return None if r is None else [short(v) for v in r]


def digest(cols, rows, ordered: bool) -> str:
    """Order-insensitive (unless ordered) digest of an answer, over normalised values (rules._canon)."""
    canon = [[list(rules._canon(v)) for v in r] for r in rows]
    if not ordered:
        canon.sort(key=lambda r: json.dumps(r))
    return hashlib.sha256(json.dumps([list(cols), canon], default=str).encode()).hexdigest()[:16]


def _metrics(eq: dict, compared: list) -> dict:
    rule = eq.get("rule", "exact")
    m = dict(eq.get("metrics") or {})
    if rule == "distinct":
        m = {c: "distinct" for c in compared if c != eq.get("key")}
    elif rule == "float_abs":
        m = {c: "float_abs" for c in compared}
    elif rule == "float":
        m = {c: "float" for c in compared}
    elif rule == "topn_by_approx_metric":
        m = {eq.get("metric", "p99"): "percentile"}
    if eq.get("tolerance") == "percentile":
        m.update({c: "percentile" for c in compared if c not in m and c not in (eq.get("keys") or [])})
    return {c: r for c, r in m.items() if c in compared}


def _keys(eq: dict, rule: str, compared: list, metrics: dict, cols: list) -> list:
    if rule == "any_n":
        return rules.row_key_columns(cols)
    if rule in KEYED or (rule == "exact_ordered" and eq.get("metrics")):
        cnt = eq.get("count")
        ks = list(eq.get("keys") or ([eq["key"]] if rule == "distinct" and eq.get("key") else
                                      [c for c in compared if c not in metrics and c != cnt]))
        return [k for k in ks if k in compared]
    return []


def _tol(eq: dict, mrule: str):
    if mrule == "float_abs":
        t = eq.get("tolerance")
        return rules._abs_tol(float(t) if isinstance(t, (int, float)) else (None if eq.get("rule") != "float_abs"
                                                                             else float(eq.get("tolerance", 0.01))))
    if mrule == "percentile":
        return rules.PCT_TOL
    if mrule == "distinct":
        return rules.DISTINCT_TOL
    if mrule == "float":
        return rules.FLOAT_REL
    return None


def tolerances(eq: dict, metrics: dict) -> dict:
    return {c: {"rule": r, "limit": _tol(eq, r)} for c, r in metrics.items()}


def _cell(mrule, tol, vo, vc, vr, passed: bool):
    """(class, abs diff, rel err os, rel err ch) of one cell pair."""
    a, b = rules.norm(vo), rules.norm(vc)
    ad = abs(a - b) if rules.is_num(a) and rules.is_num(b) else None
    eo = ec = None
    if vr is not None and mrule in ("percentile", "distinct"):
        eo, ec = rules.rel_err(vo, vr), rules.rel_err(vc, vr)
    if rules.eq_val(vo, vc) and not (eo is not None and passed is False and max(eo, ec) > tol):
        return SAME, ad, eo, ec
    if mrule == "float_abs" and rules._within_abs(vo, vc, tol):
        return WITHIN, ad, eo, ec
    if mrule == "float" and rules.eq_val(vo, vc, rules.FLOAT_REL):
        return WITHIN, ad, eo, ec
    if mrule in ("percentile", "distinct") and eo is not None and (max(eo, ec) <= tol or passed):
        # passed: the rank band of a percentile level, or a small group (D-25) the verdict accepted
        return WITHIN, ad, eo, ec
    return DIFF, ad, eo, ec


def _rkey(r):
    return json.dumps([list(rules._canon(v)) for v in r], default=str)


def _match_rows(xs, ys):
    """Identical rows paired first, the rest paired in sorted order: [(x | None, y | None)]."""
    xs, ys = sorted(xs, key=_rkey), sorted(ys, key=_rkey)
    idx = {}
    for j, r in enumerate(ys):
        idx.setdefault(_rkey(r), []).append(j)
    used, out, left = set(), [], []
    for r in xs:
        js = idx.get(_rkey(r))
        if js:
            j = js.pop(0)
            used.add(j)
            out.append((r, ys[j]))
        else:
            left.append(r)
    rest = [ys[j] for j in range(len(ys)) if j not in used]
    out += [(left[i] if i < len(left) else None, rest[i] if i < len(rest) else None)
            for i in range(max(len(left), len(rest)))]
    return out


def _pairs(eq, rule, keys, cols, ro, rc, rr):
    """([(label, row os, row ch, row ref, free)], pairing). free: the rule lets the engines return different rows
    here (rows tied at a top-N or prefix cut-off; any_n rows, each checked against the data on its own)."""
    if keys:
        ix = [cols.index(k) for k in keys]
        kf = lambda r: tuple(rules._canon(r[i]) for i in ix)
        mo, mc, mr, order = {}, {}, {}, []
        for rows, m in ((rc, mc), (ro, mo)):
            for r in rows:
                k = kf(r)
                if k not in mo and k not in mc:
                    order.append(k)
                m.setdefault(k, r)
        for r in rr or []:
            mr.setdefault(kf(r), r)
        free = rule == "any_n"
        return [(", ".join(str(x[1]) for x in k), mo.get(k), mc.get(k), mr.get(k), free) for k in order], "keys"
    k = eq.get("key")
    if rule in ("sorted_prefix", "topn_ties") and k in cols:
        # groups of equal sort values in answer order; inside a group any order; the last group (the cut-off) of
        # either answer may hold different rows
        i = cols.index(k)
        go, gc, order = {}, {}, []
        for rows, g in ((rc, gc), (ro, go)):
            for r in rows:
                v = rules._canon(r[i])
                if v not in go and v not in gc:
                    order.append(v)
                g.setdefault(v, []).append(r)
        cut = {rules._canon(rows[-1][i]) for rows in (ro, rc) if rows}
        out = []
        for v in order:
            for a, b in _match_rows(go.get(v, []), gc.get(v, [])):
                out.append(("%s = %s" % (k, v[1]), a, b, None, v in cut))
        return out, "groups of equal %s" % k
    if rule in ORDERED or rule in KEYED:       # a keyed rule without key columns: one group, rows in order
        g = lambda rows, i: rows[i] if i < len(rows) else None
        return [("row %d" % (i + 1), g(ro, i), g(rc, i), g(rr or [], i), False)
                for i in range(max(len(ro), len(rc)))], "position"
    return [("row %d" % (i + 1), a, b, None, False) for i, (a, b) in enumerate(_match_rows(ro, rc))], "sorted"


def record(eq: dict, a_os: dict | None, a_ch: dict | None, ref: dict | None = None, pred: dict | None = None,
           outcome: str | None = None, keep: int = 0) -> dict:
    """The comparison of one literal set, described (see the module doc). outcome: the verdict rules.compare gave
    (a percentile outside the relative tolerance but inside its rank band is then shown as within tolerance)."""
    eq = eq or {}
    rule = eq.get("rule", "exact")
    a_os, a_ch = a_os or {"columns": [], "rows": []}, a_ch or {"columns": [], "rows": []}
    out = {"rule": rule, "rows": {"os": len(a_os.get("rows") or []), "ch": len(a_ch.get("rows") or []),
                                  "ref": len(ref.get("rows") or []) if ref else None}}
    if pred:
        out["predicate_rows"] = pred.get("count")
        out["rows_fetched"] = {s: (None if f is None else len((f or {}).get("rows") or []))
                               for s, f in (pred.get("fetched") or {}).items()}
    try:
        sel = eq.get("columns")
        so, sc, sr = rules.select_columns(a_os, sel), rules.select_columns(a_ch, sel), rules.select_columns(ref, sel)
        cols, ro, rc = rules.align(so, sc)
    except ValueError as e:
        out.update(error=str(e), columns={"os": list(a_os.get("columns") or []),
                                          "ch": list(a_ch.get("columns") or [])})
        return out
    rr = None
    if sr and set(cols) <= set(sr.get("columns") or []):
        rx = [list(sr["columns"]).index(c) for c in cols]
        rr = [[r[i] for i in rx] for r in sr.get("rows") or []]
    compared = [c for c in (eq.get("compare") or cols) if c in cols]
    metrics = _metrics(eq, compared)
    keys = _keys(eq, rule, compared, metrics, cols)
    passed = outcome in ("match", "approx")
    pairs, how = _pairs(eq, rule, keys, cols, ro, rc, rr)
    ci = [cols.index(c) for c in compared]
    per = {c: {"same": 0, "within": 0, "differ": 0, "free": 0, "max_abs": None, "max_rel_os": None, "max_rel_ch": None}
           for c in compared}
    diffs, sample = [], []
    only = {"os": 0, "ch": 0}
    ndiff = nfree = 0
    for lab, a, b, r, free in pairs:
        if a is None or b is None:
            only["os" if b is None else "ch"] += 1
            if free:
                nfree += 1
            else:
                ndiff += 1
                if len(diffs) < DIFF_ROWS:
                    diffs.append({"at": lab, "os": _row(a), "ch": _row(b), "ref": _row(r),
                                  "columns": ["(no counterpart)"]})
            if len(sample) < keep:
                sample.append({"at": lab, "os": _row(a), "ch": _row(b), "ref": _row(r),
                               "cls": [FREE if free else NONE] * len(cols)})
            continue
        cls = [SAME] * len(cols)
        bad = []
        for c, i in zip(compared, ci):
            m = metrics.get(c)
            vr = r[i] if r is not None else None
            k, ad, eo, ec = _cell(m, _tol(eq, m) if m else None, a[i], b[i], vr, passed)
            if k == DIFF and free:
                k = FREE
            cls[i] = k
            p = per[c]
            p[{SAME: "same", WITHIN: "within", DIFF: "differ", FREE: "free"}[k]] += 1
            if ad is not None:
                p["max_abs"] = ad if p["max_abs"] is None else max(p["max_abs"], ad)
            for side, e in (("os", eo), ("ch", ec)):
                if e is not None and e != float("inf"):
                    kk = "max_rel_" + side
                    p[kk] = e if p[kk] is None else max(p[kk], e)
            if k == DIFF:
                bad.append(c)
        ndiff += int(bool(bad))
        nfree += int(not bad and FREE in cls)
        if bad and len(diffs) < DIFF_ROWS:
            diffs.append({"at": lab, "os": _row(a), "ch": _row(b), "ref": _row(r), "columns": bad})
        if len(sample) < keep:
            sample.append({"at": lab, "os": _row(a), "ch": _row(b), "ref": _row(r), "cls": cls})
    for p in per.values():
        for k in ("max_abs", "max_rel_os", "max_rel_ch"):
            if isinstance(p[k], float):
                p[k] = float("%.6g" % p[k])
    out.update(columns=cols, compared=compared, keys=keys, pairing=how, metrics=metrics,
               tolerances=tolerances(eq, metrics), paired=len(pairs) - only["os"] - only["ch"],
               only_os=only["os"], only_ch=only["ch"], per_column=per, differing=diffs,
               differing_rows=ndiff, free_rows=nfree,
               hash={"os": digest(cols, ro, rule in ORDERED), "ch": digest(cols, rc, rule in ORDERED)})
    if keep:
        out["sample"] = sample
    return out


def literal_signature(lit: dict) -> str:
    """The literal values that pick the data, without the load's own names (database, load tag, OS-OPT targets): the
    same signature in two rounds means the same question asked of the same generated data."""
    keep = {k: v for k, v in (lit or {}).items()
            if not k.startswith("os_") and k not in ("clickhouse_database", "clickstack_database", "load",
                                                                     "w2_database")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()[:12]


def rule_text(eq: dict) -> str:
    """The comparison rule of a query in plain words (docs/workloads.md section 3)."""
    eq = eq or {}
    r = eq.get("rule", "exact")
    keys = ", ".join(eq.get("keys") or []) or None
    m = eq.get("metrics") or {}
    tol = eq.get("tolerance")
    pct, dst = int(rules.PCT_TOL * 100), int(rules.DISTINCT_TOL * 100)
    met = "; ".join("%s %s" % (c, {
        "exact": "must be equal",
        "float": "must agree to 1 part in 10^9",
        "float_abs": "may differ by at most %s" % (tol if isinstance(tol, (int, float)) else 0.01),
        "percentile": "must lie within %d%% of the exact percentile (ClickHouse quantileExact), or between the exact "
                      "percentiles at the edges of its rank band; groups under %d rows are not compared"
                      % (pct, rules.PCT_MIN_N),
        "distinct": "must lie within %d%% of the exact distinct count (ClickHouse uniqExact)" % dst}.get(x, x))
        for c, x in m.items())
    base = {
        "exact": "Both answers must hold the same rows, in any order, with every value equal.",
        "exact_set": "Both answers must hold the same number of rows and the same rows, in any order, with every "
                     "value equal.",
        "exact_ordered": "Both answers must hold the same rows in the same order%s." % (
            " (groups identified by %s)" % keys if keys else ""),
        "exact_set_keys": "Both answers must hold the same groups%s, in any order; every other column must be equal."
                          % (" (identified by %s)" % keys if keys else ""),
        "distinct": "Both answers must hold the same groups; each distinct count must lie within %d%% of the exact "
                    "count (ClickHouse uniqExact)." % dst,
        "float_abs": "Both answers must hold the same rows; numbers may differ by at most %s." % (
            tol if isinstance(tol, (int, float)) else 0.01),
        "float": "Both answers must hold the same rows; numbers must agree to 1 part in 10^9.",
        "topn_ties": "Top-N by %s: both answers must be sorted the same way, end at the same cut-off value and hold "
                     "the same rows above it; rows tied at the cut-off may differ. If OS-OPT's distributed top-N "
                     "picks different rows, the answer counts as approximate when it still finds at least %d%% of "
                     "the exact rows and the ranking values are within %d%%."
                     % (eq.get("key"), int(rules.TOPN_MIN_RECALL * 100), int(rules.TOPN_MAX_REL_ERR * 100)),
        "topn_by_approx_metric": "Top-N by an approximate %s: the items must match the exact top-N, except items "
                                 "whose exact value lies within %d%% of the cut-off; counts must be equal."
                                 % (eq.get("metric", "p99"), pct),
        "any_n": "Any %s rows that satisfy the query: both answers must return min(%s, rows matching) rows, and "
                 "each returned row is fetched again from ClickHouse by its key to prove that it exists in the data, "
                 "satisfies the filter and carries the same values." % (eq.get("n", 100), eq.get("n", 100)),
        "sorted_prefix": "The first %s rows by %s: both answers must give the same sequence of %s values and the "
                         "same rows before the last tied value; each returned row is fetched again from ClickHouse "
                         "to prove that it satisfies the filter." % (eq.get("n", 50), eq.get("key"), eq.get("key")),
    }.get(r, "Rule %s." % r)
    if eq.get("columns"):
        base += " Compared on the fields %s only." % ", ".join(eq["columns"])
    if eq.get("compare"):
        base += " Compared on the columns %s only." % ", ".join(eq["compare"])
    if met:
        base += " Metrics: %s." % met
    return base
