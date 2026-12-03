# SPDX-License-Identifier: Apache-2.0
"""D-442: the independent check of the P95 figures of the two-system merged report (concise.html and index.html).

A second implementation: it reads campaign-report.json with its own code, takes each round's timed executions of
every query from TC-SER-01 (the rounds the merge compared the query on), computes each P95 by its own type-7 rule on
the recorded decimals, the geometric means, the per-query, per-round, category and overall P95 ratios and their 95%
intervals, formats each by the page's rule and compares value and text with every P95 span (data-k / data-v) of both
pages. The one primitive it shares with the generator is obench.stats.boot_quantile, whose draws define the
documented seeds (crc32('p95two:<run id>:<query>')). Result: {values, differences, diffs}; a key the check does not
know is a difference, and so is a compared query whose ratio a page does not show.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import zlib
from decimal import Decimal, localcontext

import numpy as np

from .. import stats
from . import categories as CATS

SPAN = re.compile(r'<span class="pv" data-k="([^"]*)" data-v="([^"]*)">(.*?)</span>', re.S)
PD = re.compile(r'<span class="pd" data-k="([^"]*)" data-v="([^"]*)">(.*?)</span>', re.S)
B = 10_000


def _pct95(xs) -> float:
    a = sorted(Decimal(repr(float(x))) for x in xs)
    with localcontext() as c:
        c.prec = 40
        h = Decimal(len(a) - 1) * Decimal("0.95")
        lo = int(h)
        return float(a[lo] + ((a[lo + 1] - a[lo]) * (h - lo) if lo + 1 < len(a) else 0))


def _gm(xs):
    xs = [x for x in xs if x is not None and x > 0]
    return math.exp(math.fsum(math.log(x) for x in xs) / len(xs)) if xs else None


def t_ms(v) -> str:
    return "{:,.0f}".format(v) if v >= 100 else ("%.1f" % v if v >= 1 else "%.2f" % v)


def t_x(v) -> str:
    return "%.2f\u00d7" % v


def expected(doc: dict, ids: list | None = None) -> dict:
    """{key: (value, text)} for every P95 figure the pages may show. ids (D-443, the campaign summary's check):
    the query set of the overall and category figures instead of the merge's common, scored queries."""
    runs = [r for r in doc.get("runs") or [] if isinstance(r, dict)]
    mg = doc.get("merged") or {}
    ser = ((doc.get("tests") or {}).get("per_test") or {}).get("TC-SER-01") or {}
    E, logs, per = {}, {}, {}
    for q, m in (mg.get("queries") or {}).items():
        lists = {}
        for s in ("os", "ch"):
            lists[s] = []
            for i, r in enumerate(runs):
                med = (m.get("per_stack_%s_ms" % s) or [])
                rk = str((r.get("rounds") or [None])[0])
                ms = ((((ser.get(q) or {}).get(s) or {}).get("rounds") or {}).get(rk) or {}).get("ms") \
                    if i < len(med) and med[i] is not None and isinstance(ser.get(q), dict) else None
                lists[s].append(list(ms) if ms else None)
            p = [_pct95(x) if x else None for x in lists[s]]
            g = _gm(p)
            if g is not None:
                E["t|q|%s|p95|%s" % (q, s)] = (g, t_ms(g))
                n = min(len(x) for x in lists[s] if x)
                E["t|q|%s|p95|%s|n" % (q, s)] = (n, "n=%d" % n)
        rr, lg = [], []
        for i, (a, b) in enumerate(zip(lists["os"], lists["ch"])):
            if a and b:
                rr.append(_pct95(a) / _pct95(b))
                rng = np.random.default_rng(zlib.crc32(("p95two:%s:%s" % (runs[i].get("run_id"), q)).encode()))
                lg.append(np.log(stats.boot_quantile([a], 95, B, rng) / stats.boot_quantile([b], 95, B, rng)))
            else:
                rr.append(None)
        if lg:
            g = _gm(rr)
            rep = np.vstack(lg).mean(axis=0)
            gb = np.exp(rep)              # the interval is read on the geometric-mean replicates (as suite_score)
            lo, hi = np.percentile(gb, 2.5), np.percentile(gb, 97.5)
            for k, v in (("", g), ("|lo", float(lo)), ("|hi", float(hi))):
                E["t|q|%s|r95%s" % (q, k)] = (v, t_x(v))
            logs[q], per[q] = rep, rr
    ids = [q for q in ((mg.get("common") or {}).get("ids") or [] if ids is None else ids)
           if q in logs and not CATS.unscored(q)]
    if ids:
        g = _gm([E["t|q|%s|r95" % q][0] for q in ids])
        rep = np.vstack([logs[q] for q in ids]).mean(axis=0)
        gb = np.exp(rep)
        lo, hi = float(np.percentile(gb, 2.5)), float(np.percentile(gb, 97.5))
        for k, v in (("", g), ("|lo", lo), ("|hi", hi)):
            E["t|ov|r95" + k] = (v, t_x(v))
        ps = [_gm([per[q][i] for q in ids]) for i in range(len(runs))]
        for i, v in enumerate(ps):
            if v:
                E["t|ov|r95|%d" % i] = (v, t_x(v))
        pv = [v for v in ps if v]
        if pv:
            E["t|ov|per|min"], E["t|ov|per|max"] = (min(pv), "%.2f" % min(pv)), (max(pv), "%.2f" % max(pv))
        med = (mg.get("overall") or {}).get("geomean")
        flip = med is not None and 0 < med < 1          # the leader is decided on the median headline
        # D-459: the system lower at P95, by this check's own P95 ratio; when it is not the median's side the pages
        # state both and show the P95-lower system's ratio (lead95) instead of the leader's (lead)
        s50 = "os" if flip else "ch"
        s95 = "ch" if g > 1 else "os" if g < 1 else s50
        E["t|ov|side50"], E["t|ov|side95"] = (s50, None), (s95, None)
        if med is not None and med > 0 and s95 != s50:
            for k, v in (("", g if s95 == "ch" else 1 / g), ("|lo", lo if s95 == "ch" else 1 / hi),
                         ("|hi", hi if s95 == "ch" else 1 / lo)):
                E["t|ov|lead95" + k] = (v, t_x(v))
        else:
            for k, v in (("", 1 / g if flip else g), ("|lo", 1 / hi if flip else lo), ("|hi", 1 / lo if flip else hi)):
                E["t|ov|lead" + k] = (v, t_x(v))
        for k in CATS.keys():
            m = [q for q in CATS.members(CATS.scored_only(ids), k) if q in ids]
            if m:
                v = _gm([E["t|q|%s|r95" % q][0] for q in m])
                E["t|cat|%s|r95" % k] = (v, t_x(v))
    return E


def check(pages: dict, doc: dict) -> dict:
    E = expected(doc)
    diffs, n = [], 0
    for view, page in pages.items():
        seen = set()
        for k, v, t in SPAN.findall(page or ""):
            k, t = html.unescape(k), html.unescape(re.sub(r"<[^>]+>", "", t))
            n += 1
            seen.add(k)
            if k not in E:
                diffs.append({"view": view, "key": k, "why": "unknown key"})
                continue
            want, wt = E[k]
            try:
                got = float(v)
            except ValueError:
                got = float("nan")
            if not (abs(got - want) <= 1e-9 * max(abs(want), 1e-12)) or t != wt:
                diffs.append({"view": view, "key": k, "page": [v, t], "check": [repr(want), wt]})
        if page:
            for q in (doc.get("merged") or {}).get("queries") or {}:
                k = "t|q|%s|r95" % q
                if k in E and k not in seen:
                    diffs.append({"view": view, "key": k, "why": "not shown"})
        # D-459: every statement of which system is lower, and a page that shows the overall P95 while P95 and the
        # medians point different ways must say so
        sides = set()
        for k, v, t in PD.findall(page or ""):
            k, t = html.unescape(k), html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
            n += 1
            sides.add(k)
            want = (E.get(k) or (None,))[0]
            if want is None:
                diffs.append({"view": view, "key": k, "why": "unknown key"})
            elif v != want or not (t == "CH" if want == "ch" else (t.startswith("OS") and t != "CH")):
                diffs.append({"view": view, "key": k, "page": [v, t], "check": want})
        if "t|ov|lead95" in E and seen & {"t|ov|r95", "t|ov|lead95", "t|ov|lead"}:
            for k in ("t|ov|side50", "t|ov|side95"):
                if k not in sides:
                    diffs.append({"view": view, "key": k, "why": "P95 and medians disagree and the page does not "
                                                                  "say so"})
    return {"values": n, "differences": len(diffs), "diffs": diffs[:50]}


def check_dir(out_dir: str) -> dict:
    with open(os.path.join(out_dir, "campaign-report.json"), encoding="utf-8") as f:
        doc = json.load(f)
    pages = {}
    for view, fn in (("concise", "concise.html"), ("full", "index.html")):
        p = os.path.join(out_dir, fn)
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                t = f.read()
            if "could not be built for this report" not in t:      # concise.write's fallback page keeps its role
                pages[view] = t
    return check(pages, doc)


def main(argv=None) -> int:
    import sys
    r = check_dir((argv or sys.argv[1:])[0])
    print(json.dumps(r, indent=1))
    return 1 if r["differences"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
