# SPDX-License-Identifier: Apache-2.0
"""Answer comparison under the catalog equivalence rules (docs/workloads.md section 3), engine answer vs engine answer.

Values are normalised first: timestamps to `YYYY-MM-DD hh:mm:ss[.fraction]` (trailing zeros dropped; milliseconds
for suite Q, whose layout stores milliseconds), integral floats to int, booleans to int. Columns are matched by name.
Approximate aggregates (percentile, distinct) are compared with the exact reference of the same load (ClickHouse
`quantileExact`/`uniqExact`) when one is given, otherwise with each other at the same tolerance.

Verdicts: match, approx (within the stated tolerances), mismatch, unchecked (no rule or nothing to compare).
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

TS_RX = re.compile(r"^(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.(\d+))?(?:Z|\+00:00)?$")
TOL = {"percentile": 0.10, "distinct": 0.02, "float": 1e-9}
PCT_MIN_N = 1000


def norm(v, ms=False):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, str):
        m = TS_RX.match(v)
        if m:
            frac = (m.group(3) or "")[: 3 if ms else 9].rstrip("0")
            return f"{m.group(1)} {m.group(2)}" + (f".{frac}" if frac else "")
        return v
    if isinstance(v, float) and v.is_integer() and abs(v) < 2**53:
        return int(v)
    if isinstance(v, (list, dict)):
        return json.dumps(v, sort_keys=True, default=str)
    return v


def norm_rows(rows, ms=False):
    return [[norm(x, ms) for x in r] for r in rows or []]


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def rel(a, b):
    a, b = float(a), float(b)
    return abs(a - b) / max(abs(a), abs(b), 1e-300) if a != b else 0.0


def cell_eq(a, b, rtol=1e-9, atol=0.0):
    if _num(a) and _num(b):
        if isinstance(a, int) and isinstance(b, int):
            return a == b
        return abs(a - b) <= max(atol, rtol * max(abs(a), abs(b)))
    return a == b


def align(os_cols, os_rows, ch_cols):
    if list(os_cols) == list(ch_cols):
        return os_rows, None
    for f in (lambda c: c, lambda c: c.lower()):
        a, b = [f(c) for c in os_cols], [f(c) for c in ch_cols]
        if sorted(a) == sorted(b):
            idx = [a.index(c) for c in b]
            return [[r[i] for i in idx] for r in os_rows], None
    return None, f"columns differ: os={list(os_cols)} ch={list(ch_cols)}"


def _float_cols(*rowsets):
    out = set()
    for rows in rowsets:
        for r in rows:
            for j, v in enumerate(r):
                if isinstance(v, float):
                    out.add(j)
    return out


def multiset_eq(a, b, rtol=1e-9, atol=0.0):
    if len(a) != len(b):
        return False, f"row count os={len(a)} ch={len(b)}"
    fc = _float_cols(a, b)

    def key(r):
        return json.dumps([x for j, x in enumerate(r) if j not in fc], default=str)
    ga, gb = defaultdict(list), defaultdict(list)
    for r in a:
        ga[key(r)].append(r)
    for r in b:
        gb[key(r)].append(r)
    if set(ga) != set(gb):
        only_a = [k for k in ga if k not in gb][:3]
        only_b = [k for k in gb if k not in ga][:3]
        return False, f"rows differ: only_os={only_a} only_ch={only_b}"
    for k in ga:
        if len(ga[k]) != len(gb[k]):
            return False, f"multiplicity differs for {k}"
        xa = sorted(ga[k], key=lambda r: [float(r[j] or 0) for j in sorted(fc)])
        xb = sorted(gb[k], key=lambda r: [float(r[j] or 0) for j in sorted(fc)])
        for ra, rb in zip(xa, xb):
            if not all(cell_eq(x, y, rtol, atol) for x, y in zip(ra, rb)):
                return False, f"values differ: os={ra} ch={rb}"
    return True, "equal (multiset)"


def ordered_eq(a, b, rtol=1e-9, atol=0.0):
    if len(a) != len(b):
        return False, f"row count os={len(a)} ch={len(b)}"
    for i, (x, y) in enumerate(zip(a, b)):
        if len(x) != len(y) or not all(cell_eq(p, q, rtol, atol) for p, q in zip(x, y)):
            return False, f"first difference at row {i}: os={x} ch={y}"
    return True, "equal (ordered)"


def _metric_ok(kind, v, refv, n=None):
    if kind == "exact":
        return cell_eq(v, refv, 0.0), 0.0
    if v is None or refv is None:
        return v is None and refv is None, 0.0
    e = rel(v, refv)
    if kind == "percentile" and n is not None and n < PCT_MIN_N:
        return True, 0.0
    return e <= TOL.get(kind, 1e-9), e


def resolve_col(cols, name):
    """Index of a column by exact name, else by a unique `name(` prefix (rules name PPL aggregates by function)."""
    if name in cols:
        return cols.index(name)
    hits = [i for i, c in enumerate(cols) if c.startswith(name + "(")]
    return hits[0] if len(hits) == 1 else None


def keyed_compare(cols, a, b, ref, keys, metrics, count_col=None):
    """exact_set_keys: equal key sets; each metric by its rule (approximate ones against the reference)."""
    ki = [cols.index(k) for k in keys]

    def idx(rows):
        return {tuple(r[i] for i in ki): r for r in rows}
    ia, ib = idx(a), idx(b)
    if set(ia) != set(ib):
        return "mismatch", (f"key sets differ: only_os={sorted(set(ia) - set(ib), key=str)[:3]} "
                            f"only_ch={sorted(set(ib) - set(ia), key=str)[:3]}")
    ir = idx(ref) if ref is not None else None
    approx, worst, bad = False, {}, []
    ci = cols.index(count_col) if count_col and count_col in cols else None
    for k, ra in ia.items():
        rb = ib[k]
        rr = ir.get(k) if ir is not None else None
        for m, kind in metrics.items():
            j = resolve_col(cols, m)
            if j is None:
                return "mismatch", f"metric column {m} missing"
            n = (rr or rb)[ci] if ci is not None else None
            if kind in ("percentile", "distinct"):
                approx = True
                base = rr[j] if rr is not None else rb[j]
                for side, row in (("os", ra), ("ch", rb)) if rr is not None else (("os", ra),):
                    ok, e = _metric_ok(kind, row[j], base, n)
                    worst[m] = max(worst.get(m, 0.0), e)
                    if not ok:
                        bad.append(f"{k}:{m} {side}={row[j]} ref={base} rel={e:.4f}")
            else:
                ok = cell_eq(ra[j], rb[j])
                if not ok:
                    bad.append(f"{k}:{m} os={ra[j]} ch={rb[j]}")
    if bad:
        return "mismatch", f"{len(bad)} cells out: {bad[:3]}; worst {worst}"
    return ("approx" if approx else "match"), (f"within tolerance; worst rel {worst}" if approx else "equal by key")


def strip_limit(sql: str) -> str:
    """Predicate-only form of a row fetch: drop `LIMIT n BY ...` and the final `LIMIT n`."""
    sql = re.sub(r"\s+LIMIT\s+\d+\s+BY\s+[\w`.]+(\s*,\s*[\w`.]+)*", "", sql.strip(), flags=re.I)
    return re.sub(r"\s+LIMIT\s+\d+\s*$", "", sql, flags=re.I)


def compare(eq: dict, os_cols, os_rows, ch_cols, ch_rows, *, ref_cols=None, ref_rows=None, ch_exec=None,
            ch_sql=None, ms=False):
    """-> (verdict, detail)."""
    rule = (eq or {}).get("rule") or ""
    if not rule:
        return "unchecked", "no rule"
    if not os_rows and not ch_rows:
        return "match", "both empty"
    sel = eq.get("columns")
    if sel:   # D-104: compare on these fields only (a query that returns every field, attribute maps included)
        for name, cs in (("os", os_cols), ("ch", ch_cols)):
            miss = [c for c in sel if c not in cs]
            if miss:
                return "mismatch", "%s: compared fields missing: %s" % (name, miss)
        os_rows = [[r[list(os_cols).index(c)] for c in sel] for r in os_rows]
        ch_rows = [[r[list(ch_cols).index(c)] for c in sel] for r in ch_rows]
        if ref_rows is not None and all(c in ref_cols for c in sel):
            ref_rows = [[r[list(ref_cols).index(c)] for c in sel] for r in ref_rows]
            ref_cols = list(sel)
        os_cols = ch_cols = list(sel)
    a0, why = align(os_cols, norm_rows(os_rows, ms), ch_cols)
    if a0 is None:
        return "mismatch", why
    a, b, cols = a0, norm_rows(ch_rows, ms), list(ch_cols)
    ref = None
    if ref_rows is not None:
        ref, why = align(ref_cols, norm_rows(ref_rows, ms), ch_cols)
        if ref is None:
            return "mismatch", "reference " + why

    if rule in ("exact", "exact_set", "float"):
        ok, d = multiset_eq(a, b)
        return ("match" if ok else "mismatch"), d
    if rule == "exact_ordered":
        ok, d = ordered_eq(a, b)
        if not ok and eq.get("key") is None and eq.get("keys") is None:
            ok2, d2 = multiset_eq(a, b)
            if ok2:
                return "mismatch", d + " (same rows, different order)"
        if not ok and (eq.get("metrics") or {}):
            keys = eq.get("keys") or [eq["key"]]
            ki = [cols.index(k) for k in keys]
            if [[r[i] for i in ki] for r in a] != [[r[i] for i in ki] for r in b]:
                return "mismatch", "key order differs"
            metrics = dict(eq["metrics"])
            for c in cols:
                if c not in keys and c not in metrics:
                    metrics[c] = "exact"
            return keyed_compare(cols, a, b, ref, keys, metrics, eq.get("count"))
        return ("match" if ok else "mismatch"), d
    if rule == "float_abs":
        ok, d = multiset_eq(a, b, rtol=0.0, atol=float(eq.get("tolerance", 0.01)))
        return ("match" if ok else "mismatch"), d
    if rule == "exact_set_keys":
        metrics = {}
        for m, kind in (eq.get("metrics") or {}).items():
            j = resolve_col(cols, m)
            metrics[cols[j] if j is not None else m] = kind
        keys = eq.get("keys") or [c for c in cols if c not in metrics]
        for c in cols:
            if c not in keys and c not in metrics:
                metrics[c] = "exact"
        return keyed_compare(cols, a, b, ref, keys, metrics, eq.get("count"))
    if rule == "distinct":
        keys = [eq["key"]] if eq.get("key") else []
        metrics = {c: "distinct" for c in cols if c not in keys}
        if not keys:
            if len(a) != len(b):
                return "mismatch", f"row count os={len(a)} ch={len(b)}"
            a, b, ref = [[0] + r for r in a], [[0] + r for r in b], ([[0] + r for r in ref] if ref else None)
            cols, keys = ["_k"] + cols, ["_k"]
        return keyed_compare(cols, a, b, ref, keys, metrics)
    if rule == "topn_by_approx_metric":
        m = eq["metric"]
        cnt = eq.get("count")
        keys = [c for c in cols if c not in (m, cnt)]
        ka = {tuple(r[cols.index(k)] for k in keys) for r in a}
        kb = {tuple(r[cols.index(k)] for k in keys) for r in b}
        if len(a) != len(b):
            return "mismatch", f"row count os={len(a)} ch={len(b)}"
        if ka == kb:
            metrics = {m: "percentile"}
            if cnt:
                metrics[cnt] = "exact"
            return keyed_compare(cols, a, b, ref, keys, metrics, cnt)
        base = ref if ref is not None else b
        if not base:
            return "mismatch", "item sets differ and no reference"
        cutoff = base[-1][cols.index(m)]
        refm = {tuple(r[cols.index(k)] for k in keys): r[cols.index(m)] for r in base}
        far = [k for k in ka ^ kb if k in refm and rel(refm[k], cutoff) > TOL["percentile"]]
        return ("approx", "item sets differ only near the cut-off") if not far else \
            ("mismatch", f"item sets differ away from the cut-off: {far[:3]}")
    if rule == "topn_ties":
        k = cols.index(eq["key"])
        if len(a) != len(b):
            return "mismatch", f"row count os={len(a)} ch={len(b)}"
        if not a:
            return "match", "both empty"
        va, vb = sorted((r[k] for r in a), reverse=True), sorted((r[k] for r in b), reverse=True)
        if va != vb:
            return "mismatch", f"ranking values differ: os={va[:5]} ch={vb[:5]}"
        cut = va[-1]
        ok, d = multiset_eq([r for r in a if r[k] != cut], [r for r in b if r[k] != cut])
        return ("match" if ok else "mismatch"), ("rows above the cut-off equal; tied group at the cut-off "
                                                 "has the same size" if ok else d)
    if rule == "sorted_prefix":
        k = cols.index(eq["key"])
        if len(a) != len(b):
            return "mismatch", f"row count os={len(a)} ch={len(b)}"
        if [r[k] for r in a] != [r[k] for r in b]:
            return "mismatch", "sort-key sequences differ"
        if not a:
            return "match", "both empty"
        last = a[-1][k]
        ok, d = multiset_eq([r for r in a if r[k] != last], [r for r in b if r[k] != last])
        return ("match" if ok else "mismatch"), ("sort keys equal; rows equal per key group except the last "
                                                 "(predicate not re-checked)" if ok else d)
    if rule == "any_n":
        n = int(eq.get("n", 0) or 0)
        if len(a) != len(b) or (n and len(a) > n):
            return "mismatch", f"row count os={len(a)} ch={len(b)} n={n}"
        dc = eq.get("distinct")
        if dc and dc in cols:
            j = cols.index(dc)
            if len({json.dumps(r[j]) for r in a}) != len(a):
                return "mismatch", f"{dc} values not distinct on os"
        if "row_id" in cols and ch_exec and ch_sql and a:
            j = cols.index("row_id")
            ids = sorted({int(r[j]) for r in a})
            res = ch_exec(f"SELECT * FROM ({strip_limit(ch_sql)}) WHERE row_id IN ({', '.join(map(str, ids))})")
            if res.status != "ok":
                return "mismatch", f"predicate check failed: {res.error}"
            al, why = align(res.columns, norm_rows(res.rows, ms), cols)
            if al is None:
                return "mismatch", "predicate check " + why
            by = {r[j]: r for r in al}
            bad = [r for r in a if by.get(r[j]) is None or not all(cell_eq(x, y) for x, y in zip(r, by[r[j]]))]
            if bad:
                return "mismatch", f"{len(bad)} os rows not found with equal values on ch: {bad[:2]}"
            return "match", "row count equal; every os row exists on ch with equal values (by row_id)"
        return "approx", "row count equal (rows not checked by row_id)"
    return "unchecked", f"rule {rule} not implemented"


def degenerate(rows) -> bool:
    """True when the answer carries no information (no rows, or only zeros/empty strings/nulls)."""
    if not rows:
        return True
    for r in rows:
        for v in r:
            if v not in (0, 0.0, "", None, "0"):
                return False
    return True
