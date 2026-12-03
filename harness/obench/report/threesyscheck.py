# SPDX-License-Identifier: Apache-2.0
"""D-424: the independent check of the three-system round report (threesys.py, threesys_page.py).

A second implementation: it reads the two campaign-report.json files with its own code, derives every figure the
pages show (the query sets, the three pairs, the matrix, the per-query rows, storage, load and load errors, first
run, time-range points, answer counts, settings, cost, drift), formats each by the pages' stated rules with its own
formatter, and compares value and text with every number span of both pages (data-k / data-v). It shares no code
with the generator; the one primitive both use is obench.stats.boot_medians, whose random draws define the
documented seeds. Result: {values, differences, diffs, unknown}; a key the check does not know is a difference.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import zlib
from decimal import Decimal, ROUND_HALF_UP

import numpy as np

from .. import stats

SPAN = re.compile(r'<span class="n[^"]*" data-k="([^"]*)" data-v="([^"]*)">(.*?)</span>', re.S)
NM = {"ch": "CH", "opt": "OS-OPT", "gen": "OS-GEN", "ch2": "CH job 2"}
VSYS = {"all": ("ch", "opt", "gen"), "opt_ch": ("opt", "ch"), "gen_ch": ("gen", "ch2"), "gen_opt": ("gen", "opt")}


def _oskey(j):
    return {1: "opt", 2: "gen"}.get(j, "os%d" % j)


def _chkey(j):
    return "ch" if j == 1 else "ch%d" % j


def _general(d):
    """Whether every round of a document ran the general engine, from its own hardware records."""
    hw = (d.get("systems") or {}).get("hardware") or {}
    ms = []
    for r in d.get("runs") or []:
        o = (hw.get(r.get("run_id")) or {}).get("os") or {}
        ms.append(str(o.get("engine_mode") or (o.get("domain_config") or {}).get("engine_mode") or "").upper())
    return bool(ms) and all(m == "GENERAL" for m in ms)


def _named(d):
    """D-453: the os_system a document records for its rounds (one name), else None."""
    rec = ((d.get("systems") or {}).get("os_system")) or {}
    ns = {str(rec[r["run_id"]]) for r in d.get("runs") or [] if rec.get(r.get("run_id"))}
    return ns.pop() if len(ns) == 1 else None


def _r(v, nd):
    return Decimal(v).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP)


def t_ms(v):
    return str(_r(abs(v), 1)) if abs(v) < 100 else "{:,}".format(int(_r(abs(v), 0)))


def t_x(v):
    return "%s\u00d7" % _r(v, 2)


def t_int(v):
    return "{:,}".format(int(v))


def _jl(p):
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def _gm(xs):
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


def _qk(q):
    m = re.match(r"([A-Za-z]*)(\d+)(.*)", q)
    return (m.group(1), int(m.group(2)), m.group(3)) if m else (q, 0, "")


class Truth:
    """Every figure, recomputed from the two documents."""

    def __init__(self, d1, d2, dirs=None, more=()):
        ds = [d1, d2] + list(more)
        self.n = len(ds)
        JJ = range(1, self.n + 1)
        self.d = {j: d for j, d in zip(JJ, ds)}
        self.dirs = dirs or {}
        self._ev = {}
        self.run = {j: self.d[j]["runs"][0] for j in JJ}
        self.rid = {j: self.run[j]["run_id"] for j in JJ}
        self.where = {"ch": (1, "ch"), "opt": (1, "os"), "gen": (2, "os"), "ch2": (2, "ch")}
        for j in JJ:
            self.where[_oskey(j)] = (j, "os")
            self.where[_chkey(j)] = (j, "ch")
        self.oss = [_oskey(j) for j in JJ]
        self.ctl = [_chkey(j) for j in JJ if j > 1]
        self.S = ["ch"] + self.oss
        # the names the pages give each system: short (verdicts) and long (tooltips)
        self.nm = dict(NM)
        self.name = {"ch": "ClickHouse", "opt": "OS-OPT", "gen": "OS-GEN", "ch2": "ClickHouse (job 2)"}
        for j in JJ:
            o, c = _oskey(j), _chkey(j)
            if j > 2:
                base = "OS-GEN" if _general(self.d[j]) else "OS-OPT"
                self.nm[o], self.name[o] = "%s job %d" % (base, j), "%s (job %d)" % (base, j)
                self.nm[c], self.name[c] = "CH job %d" % j, "ClickHouse (job %d)" % j
            if _named(self.d[j]):
                self.nm[o] = self.name[o] = _named(self.d[j])
        # every pair: each OpenSearch system against its own job's ClickHouse, then each pair of OpenSearch systems
        self.pairs = {"%s_ch" % o: (o, _chkey(j)) for j, o in zip(JJ, self.oss)}
        for i in range(self.n):
            for k in range(i + 1, self.n):
                self.pairs["%s_%s" % (self.oss[k], self.oss[i])] = (self.oss[k], self.oss[i])
        self.vsys = dict({"all": tuple(self.S)}, **self.pairs)
        un = set()
        for d in ds:
            un |= set((d.get("catalog") or {}).get("unscored") or {})
        self.med, self.ms, self.fail = {}, {}, {}
        for s, (j, k) in self.where.items():
            d = self.d[j]
            self.med[s] = {q: v[k + "_ms"] for q, v in d["merged"]["queries"].items() if v.get(k + "_ms") is not None}
            ser = d["tests"]["per_test"].get("TC-SER-01") or {}
            self.ms[s] = {q: ((v.get(k) or {}).get("rounds") or {}).get("1", {}).get("ms") for q, v in ser.items()}
            r = self.run[j]
            jf = (r.get("excluded") or {}).get("failed") or []
            sf = r.get("serial_failures") or {}
            self.fail[s] = {q for q in jf if (not sf.get(q)) or any(x.get("system") == k for x in sf[q])}
        qs = set()
        for s in self.where:
            qs |= set(self.med[s]) | {q for q, v in self.ms[s].items() if v} | self.fail[s]
        self.cand = sorted((q for q in qs if q not in un), key=_qk)
        self.sc = {}
        for s, (j, k) in self.where.items():
            r = self.run[j]
            ex = r.get("excluded") or {}
            jf = set(ex.get("failed") or [])
            ids = set(r.get("scored_ids") or [])
            out = []
            for q in self.cand:
                if q in self.fail[s] or q not in self.med[s]:
                    continue
                if k == "os" and (q in set(ex.get("answers") or []) or (q not in ids and q not in jf)):
                    continue
                out.append(q)
            self.sc[s] = out
        self.three = [q for q in self.cand if all(q in self.sc[s] for s in self.S)]
        self.pq = {k: [q for q in self.cand if q in self.sc[a] and q in self.sc[b]] for k, (a, b) in self.pairs.items()}
        self.aa = {s: (((self.d[j].get("summary") or {}).get("runs") or {}).get(self.rid[j]) or {}).get(
            "aa_drift_p90", {}).get(k) for s, (j, k) in self.where.items()}
        self.cmp, self.ov = {}, {}
        for key, j, a, b in (("%s_ch" % o, j, o, "ch") for j, o in zip(JJ, self.oss)):
            sq = self.d[j]["summary"]["runs"][self.rid[j]]["queries"]
            self.cmp[key] = {}
            for q in self.pq[key]:
                c = sq[q]
                f = {"lower latency: os": a, "lower latency: ch": b}.get(c["reading"], "nd")
                self.cmp[key][q] = (c["ratio"], c["lo"], c["hi"], f)
            o = self.run[j]["overall"]
            self.ov[key] = (o["geomean"], o["lo"], o["hi"])
        self.thr = {}
        for pk, (a, b) in self.pairs.items():
            thr = max([0.05] + [x for x in (self.aa[a], self.aa[b]) if x is not None])
            self.thr[pk] = thr
            if pk.endswith("_ch"):
                continue
            self.cmp[pk], logs = {}, []
            for q in self.pq[pk]:
                rng = np.random.default_rng(zlib.crc32(("%s:%s:%s" % (pk, self.rid[2], q)).encode()))
                num = stats.boot_medians([list(self.ms[a][q])], 10000, rng)
                den = stats.boot_medians([list(self.ms[b][q])], 10000, rng)
                rr = num / den
                ratio = self.med[a][q] / self.med[b][q]
                lo, hi = float(np.percentile(rr, 2.5)), float(np.percentile(rr, 97.5))
                f = (a if ratio < 1 else b) if ((lo > 1 or hi < 1) and abs(ratio - 1) > thr) else "nd"
                self.cmp[pk][q] = (ratio, lo, hi, f)
                logs.append(np.log(rr))
            if logs:
                g = np.exp(np.mean(np.vstack(logs), axis=0))
                self.ov[pk] = (_gm([self.cmp[pk][q][0] for q in self.pq[pk]]),
                               float(np.percentile(g, 2.5)), float(np.percentile(g, 97.5)))
            else:
                self.ov[pk] = (None, None, None)
        # D-441: the P95 figures, recomputed with this module's own percentile and the shared bootstrap primitive
        self.c95, self.o95 = {}, {}
        for k, (a, b) in self.pairs.items():
            self.c95[k], logs5 = {}, []
            for q in self.pq[k]:
                xa, xb = self.execs(a, q), self.execs(b, q)
                rng = np.random.default_rng(zlib.crc32(("p95:%s:%s:%s" % (k, self.rid[2], q)).encode()))
                rr = stats.boot_quantile([xa], 95.0, 10000, rng) / stats.boot_quantile([xb], 95.0, 10000, rng)
                self.c95[k][q] = (self.pctl(xa, 95) / self.pctl(xb, 95), float(np.percentile(rr, 2.5)),
                                  float(np.percentile(rr, 97.5)))
                logs5.append(np.log(rr))
            if logs5:
                g = np.exp(np.mean(np.vstack(logs5), axis=0))
                self.o95[k] = (_gm([self.c95[k][q][0] for q in self.pq[k]]), float(np.percentile(g, 2.5)),
                               float(np.percentile(g, 97.5)))
            else:
                self.o95[k] = (None, None, None)

    def p95(self, s, q):
        xs = self.execs(s, q)
        if not xs:
            raise ValueError("no executions of %s on %s" % (q, s))
        return self.pctl(xs, 95)

    def sp95(self, c="ch2"):
        sp = [q for q in self.cand if q in self.sc["ch"] and q in self.sc[c]]
        return sp, [self.p95(c, q) / self.p95("ch", q) for q in sp]

    def p95cell(self, s, q, tail):
        """A P95 cell (tail []) or its count (tail ['n'], shown under 20 executions only)."""
        if tail and tail[0] == "n":
            n = len(self.execs(s, q))
            if n >= 20:
                raise ValueError("a count shown for %s %s with %d executions" % (q, s, n))
            return n, "n=%d" % n
        v = self.p95(s, q)
        return v, t_ms(v)

    def pt(self, j, t):
        return self.d[j]["tests"]["per_test"].get(t) or {}

    # ------------------------------------------------------------------ key -> (value, text)
    def sides(self, pk):
        """D-459: (median-lower system, P95-lower system, called on medians, P95 interval off 1) of a pair; a P95
        ratio of exactly 1 favours neither. D-460: where the medians call no side and the whole P95 interval lies on
        one side of 1, the P95-lower system is the one that interval names."""
        a, b = self.pairs[pk]
        g, lo, hi = self.ov[pk]
        g5, lo5, hi5 = self.o95[pk]
        if g is None or g5 is None:
            return None, None, False, False
        s50 = b if g >= 1 else a
        s95 = a if g5 < 1 else b if g5 > 1 else s50
        called = bool(lo > 1 or hi < 1)
        called95 = lo5 is not None and hi5 is not None and (lo5 > 1 or hi5 < 1)
        if not called and called95:
            s95 = b if lo5 > 1 else a
        return s50, s95, called, called95

    def po_sides(self, v):
        return self.sides(v)[:2]

    def value(self, parts):
        p0 = parts[0]
        if p0 == "mx":
            r, c, what = parts[1], parts[2], parts[3]
            k = "%s_%s" % (r, c) if "%s_%s" % (r, c) in self.ov else "%s_%s" % (c, r)
            a = k.split("_")[0]
            g = self.ov[k][0]                          # the median decides the side (D-441)
            g5, lo, hi = self.o95[k]
            inv = a != r
            if inv:
                g, g5, lo, hi = 1 / g, 1 / g5, 1 / hi, 1 / lo
            if what == "x":
                v = g5 if g >= 1 else 1 / g5
                return (v, t_x(v)) if v >= 1 else (1 / v, t_x(1 / v))      # D-459: the P95-lower system's ratio
            if what in ("side50", "side95"):           # D-459, D-460: shown only where a rule names a P95 side
                s, a0 = self.sides(k)[0 if what == "side50" else 1], self.pairs[k][0]
                # the matrix names the systems by its row and column (CH, not job 2's ClickHouse key)
                return (s if s == a0 else (c if r == a0 else r)), None
            if what in ("geo", "lo", "hi"):
                v = {"geo": g5, "lo": lo, "hi": hi}[what]
                return v, t_x(v)
            if what == "q":
                return len(self.pq[k]), t_int(len(self.pq[k]))
            if what == "n":
                v = parts[4]
                n = sum(1 for q in self.pq[k] if self.cmp[k][q][3] == v)
                return n, t_int(n)
        if p0 == "gm":
            v = _gm([self.p95(parts[1], q) for q in self.three])
            return v, "%s" % _r(v, 1)
        if p0 == "three":
            return len(self.three), t_int(len(self.three))
        if p0 == "sp":
            if parts[1] in self.ctl:                   # D-453: a later job's ClickHouse control
                c, parts = parts[1], parts[1:]
            else:
                c = "ch2"
            sp, rs = self.sp95(c)
            if parts[1] == "n":
                return len(sp), t_int(len(sp))
            if parts[1] == "geo":
                v = _gm(rs)
                return v, t_x(v)
            if parts[1] == "max":
                v = max(rs, key=lambda x: abs(math.log(x)))
                return v, t_x(v)
            if parts[1] == "med":
                v = math.exp(float(np.median(sorted(abs(math.log(x)) for x in rs)))) - 1
                return v, "%s%%" % _r(v * 100, 1)
        if p0 == "pn":
            return len(self.pq[parts[1]]), t_int(len(self.pq[parts[1]]))
        if p0 == "thr":
            v = self.thr[parts[1]]
            return v, "%s%%" % _r(v * 100, 1)
        if p0 == "q":
            q = parts[1]
            if parts[2] == "p95":
                return self.p95cell(parts[3], q, parts[4:])
            if parts[2] == "sp95":
                c = parts[3] if len(parts) > 3 else "ch2"
                if c not in self.ctl or q not in self.sc["ch"] or q not in self.sc[c]:
                    raise ValueError("no control ratio for %s" % q)
                x = self.p95(c, q) / self.p95("ch", q)
                return x, t_x(x)
            c = self.cmp[parts[2]][q]
            if parts[3] == "r95":
                x = self.c95[parts[2]][q][0]
                return x, t_x(x)
            if parts[3] == "v":
                return c[3], "no diff." if c[3] == "nd" else self.nm[c[3]]
        if p0 == "p":
            v, q, what = parts[1], parts[2], parts[3]
            c = self.cmp[v][q]
            a, b = self.vsys[v]
            if what in ("a", "b"):
                return self.p95cell(a if what == "a" else b, q, parts[4:])
            if what == "v":
                return c[3], "no diff." if c[3] == "nd" else self.nm[c[3]]
            x = dict(zip(("r95", "lo95", "hi95"), self.c95[v][q]))[what]
            return x, t_x(x)
        if p0 == "po":
            v, what = parts[1], parts[2]
            if what == "n":
                return len(self.pq[v]), t_int(len(self.pq[v]))
            if what in ("side50", "side95"):           # D-459
                return self.po_sides(v)[0 if what == "side50" else 1], None
            x = dict(zip(("geo", "lo", "hi"), self.o95[v]))[what]
            return x, t_x(x)
        if p0 == "sc":
            n = len(self.three) if parts[1] == "three" else len(self.sc[parts[1]])
            return n, t_int(n)
        if p0 == "st":
            s, t, what = parts[2], parts[3], parts[4]
            j, k = self.where[s]
            rr = (self.pt(j, "TC-STO-01").get("%s/%s" % (k, t)) or {})["rounds"]["1"]
            x = {"gb": rr["gb"], "bpr": rr.get("bytes_per_row"), "pq": rr.get("ratio_vs_parquet")}[what]
            return x, ("%s GB" % _r(x, 3)) if what == "gb" else ("%s" % _r(x, 1)) if what == "bpr" else t_x(x)
        if p0 in ("sto", "ld") and parts[2] in ("r", "x"):
            a, b = parts[3], parts[4]
            x = self._tot(p0, a) / self._tot(p0, b)
            x = x if parts[2] == "r" else max(x, 1 / x)
            return x, t_x(x)
        if p0 == "ld":
            s, what = parts[2], parts[3]
            j, k = self.where[s]
            rr = self.pt(j, "TC-ING-01")[k]["rounds"]["1"]
            if what == "rows":
                return rr["rows"], t_int(rr["rows"])
            if what == "sec":
                return rr["seconds"], "%s s" % _r(rr["seconds"], 1)
            return rr["rows_per_s"], "{:,}".format(int(_r(rr["rows_per_s"], 0)))
        if p0 in ("le", "lee"):
            s, rnd = parts[1], parts[2]
            j, k = self.where[s]
            ing = self.pt(j, "TC-ING-01")[k]
            if p0 == "le":
                v, rest = ing["load_errors"][rnd], parts[3:]
            else:
                v = [x for x in ing["load_errors_earlier"][rnd] if str(x.get("attempt")) == parts[3]][0]
                rest = parts[4:]
            if rest[0] == "wr":
                x = v["with_retries"]["bulks_resent" if rest[1] == "b" else "items_resent_total"] or 0
                return x, t_int(x)
            tv = v["targets"][rest[0]]
            if rest[1] == "more":
                x = (tv.get("requests_total") or 0) - len(tv.get("requests") or [])
                return x, t_int(x)
            if rest[1].startswith("g"):
                g = tv["groups"][int(rest[1][1:])]
                x = g[{"count": "count", "resent": "resent", "acc": "accepted_after_resend", "unres": "unresolved",
                       "nst": "not_stored"}[rest[2]]] or 0
                return x, t_int(x)
            rq = tv["requests"][int(rest[1][1:])]
            if rest[2] == "el":
                return rq["elapsed_ms"], "%s" % _r(rq["elapsed_ms"], 1)
            return rq["count"] or 0, t_int(rq["count"] or 0)
        if p0 == "fr":
            v = parts[1]
            ss = self.vsys[v]
            F = {s: self._first(s) for s in ss}
            order = sorted(set().union(*[set(F[s]) for s in ss]), key=_qk)
            qs = [q for q in order if all(F[s].get(q) is not None for s in ss)]
            if parts[2] == "n":
                return len(qs), t_int(len(qs))
            if parts[2] == "gm":
                x = _gm([F[parts[3]][q] for q in qs])
                return x, "%s" % _r(x, 1)
            x = F[parts[3]][parts[2]]
            return x, t_ms(x)
        if p0 == "win":
            q, s, step = parts[1], parts[2], parts[3]
            j, k = self.where[s]
            pts = self.pt(j, "TC-WIN-01")["points"][q][k]["1"]
            x = [p[1] for p in pts if str(p[0]) == step][0]
            return x, t_ms(x)
        if p0 == "d" and parts[2] in ("st", "cp", "w", "an"):
            return self.detail(parts[1], parts[2:])
        if p0 == "ap" and parts[1] == "sf":
            files = self.schema_status()
            n = sum(1 for x in files if x) if parts[2] == "match" else len(files)
            return n, t_int(n)
        if p0 == "d":
            q, s, f = parts[1], parts[2], parts[3]
            j, k = self.where[s]
            r = self.pt(j, "TC-SER-01")[q][k]["rounds"]["1"]
            x = r.get(f) or 0 if f in ("n", "errors") else r[f]
            return x, t_int(x) if f in ("n", "errors") else t_ms(x)
        if p0 == "it":
            s, t, f = parts[1], parts[2], parts[3]
            j, k = self.where[s]
            v = self.pt(j, "TC-ING-01")[k]["timings"]["1"][t]["time_to_queryable_s" if f == "q" else
                                                                  "time_to_settled_s"]
            return v, "%s s" % _r(v, 1)
        if p0 == "cal":
            s, f = parts[1], parts[2]
            j, k = self.where[s]
            v = self.pt(j, "TC-CAL-01")[k]["rounds"]["1"][f]
            return (v, t_int(v)) if f == "n" else (v, t_ms(v))
        if p0 == "ans":
            j, t, k = int(parts[1]), parts[2], parts[3]
            x = self.pt(j, t)["1"]["counts"][k]
            return x, t_int(x)
        if p0 == "set":
            SS = [self._settings(j) for j in sorted(self.d)]
            keys = set().union(*SS)
            if parts[1] == "n":
                return len(keys), t_int(len(keys))
            n = sum(1 for k in keys if any((d.get(k) or {}).get("value") != (SS[0].get(k) or {}).get("value")
                                           for d in SS[1:]))
            return n, t_int(n)
        if p0 == "cost":
            c = self.d[int(parts[1])]["tests"]["cost"]["1"]
            x = c["hours" if parts[2] == "h" else "usd"]
            return x, "%s" % _r(x, 1)
        if p0 == "aa":
            x = self.aa[parts[1]]
            return x, "%s%%" % _r(x * 100, 1)
        raise KeyError(parts)

    # ------------------------------------------------------------------ D-431 to D-433 (round 3)
    def execs(self, s, q):
        j, k = self.where[s]
        v = ((self.pt(j, "TC-SER-01").get(q) or {}).get(k) or {}).get("rounds", {}).get("1", {}).get("ms")
        return list(v) if v else []

    @staticmethod
    def pctl(xs, p):
        """Linear-interpolation percentile, exact on the recorded decimals, returned as a float."""
        import decimal
        with decimal.localcontext() as ctx:
            ctx.prec = 40
            a = sorted(Decimal(repr(float(x))) for x in xs)
            pos = Decimal(len(a) - 1) * Decimal(p) / 100
            i = int(pos)
            return float(a[i] if i + 1 >= len(a) else a[i] + (a[i + 1] - a[i]) * (pos - i))

    def stat(self, s, q, f):
        import decimal
        decimal.getcontext().prec = 40
        xs = self.execs(s, q)
        if not xs:
            raise ValueError("no executions of %s on %s" % (q, s))
        n = len(xs)
        dx = [Decimal(repr(float(x))) for x in xs]
        dmean = sum(dx) / n
        dsd = (sum((x - dmean) ** 2 for x in dx) / n).sqrt()
        mean, sd = float(dmean), float(dsd)
        if f == "n":
            return n, t_int(n)
        if f in ("min", "max"):
            v = min(xs) if f == "min" else max(xs)
        elif f == "mean":
            v = mean
        elif f == "sd":
            v = sd
        elif f == "cv":
            v = float(dsd / dmean)
            return v, "%s%%" % _r(v * 100, 1)
        else:
            v = self.pctl(xs, int(f[1:]))
        return v, t_ms(v)

    def evidence(self, j):
        if j not in self._ev:
            out = {}
            d = self.dirs.get(j)
            idx = os.path.join(d, "evidence.json") if d else None
            if idx and os.path.isfile(idx):
                for f in _jl(idx).get("files") or []:
                    p = os.path.join(d, f.get("file") or "")
                    if f.get("file") and os.path.isfile(p):
                        for x in _jl(p).get("sets") or []:
                            out.setdefault(x.get("qid"), []).append(x)
            for q in out:
                out[q].sort(key=lambda y: (str(y.get("test")), int(y.get("literal_set") or 0)))
            self._ev[j] = out
        return self._ev[j]

    def detail(self, q, rest):
        kind = rest[0]
        if kind == "st":
            s, f = rest[1], rest[2]
            j, k = self.where[s]
            if f == "errors":
                v = self.pt(j, "TC-SER-01")[q][k]["rounds"]["1"].get("errors") or 0
                return v, t_int(v)
            if f == "first":
                v = self.pt(j, "TC-SER-02")[q][k]["rounds"]["1"]
                return v, t_ms(v)
            if f == "aa":
                v = self.aa[s]
                return v, "%s%%" % _r(v * 100, 1)
            return self.stat(s, q, f)
        if kind == "cp":
            pk, what = rest[1], rest[2]
            c = self.cmp[pk][q]
            if what in ("r95", "lo95", "hi95"):
                v = dict(zip(("r95", "lo95", "hi95"), self.c95[pk][q]))[what]
                return v, t_x(v)
            if what == "v":
                return c[3], "no diff." if c[3] == "nd" else self.nm[c[3]]
            if what == "thr":
                if not pk.endswith("_ch"):
                    v = self.thr[pk]
                else:
                    j = self.where[pk[:-3]][0]
                    v = self.d[j]["summary"]["runs"][self.rid[j]]["queries"][q]["threshold"]
                return v, "%s%%" % _r(v * 100, 1)
            v = {"ratio": c[0], "lo": c[1], "hi": c[2]}[what]
            return v, t_x(v)
        if kind == "w":
            s, step = rest[1], rest[2]
            j, k = self.where[s]
            pts = self.pt(j, "TC-WIN-01")["points"][q][k]["1"]
            v = [p[1] for p in pts if str(p[0]) == step][0]
            return v, t_ms(v)
        if kind == "an":
            j, i = int(rest[1]), int(rest[2])
            x = self.evidence(j)[q][i]
            if rest[3] == "shown":
                n = len([r for r in (x.get("record") or {}).get("rows_shown") or []
                         if set(str(r.get("cls") or "")) - {"=", "*"}][:10])
                return n, t_int(n)
            if rest[3] == "differ":
                v = (x.get("record") or {}).get("differing_rows")
                return v, t_int(v)
            v = (x.get(rest[3]) or {})["n_rows" if rest[4] == "rows" else "n_bytes"]
            return v, t_int(v)
        raise KeyError(rest)

    def schema_status(self):
        """For every (path, sha256) a job recorded: whether the code tree holds that file with that sha256."""
        import hashlib
        root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..",
                                            "schemas"))
        seen, out = set(), []
        for j in sorted(self.d):
            files = (((self.d[j].get("systems") or {}).get("schemas") or {}).get("run_schema_files") or {}).get(
                "files") or {}
            for p, h in files.items():
                if (p, h) in seen:
                    continue
                seen.add((p, h))
                f = os.path.abspath(os.path.join(root, p))
                ok = f.startswith(root + os.sep) and os.path.isfile(f)
                if ok:
                    with open(f, "rb") as fh:
                        ok = hashlib.sha256(fh.read()).hexdigest() == h
                out.append(ok)
        return out

    def tip(self, parts):
        """The text of a tooltip (data-t key), recomputed."""
        kind, q, s = parts[0], parts[1], parts[2]
        name = self.name[s]
        if kind in ("fl", "fz"):                       # D-436: the failed timed executions
            j, k = self.where[s]
            recs = [f for f in (self.run[j].get("serial_failures") or {}).get(q) or []
                    if f.get("system") == k and f.get("test") == "TC-SER-01"]
            if not recs:
                raise ValueError("no failed execution of %s on %s" % (q, s))
            kinds = {}
            for f in recs:
                for a, b in (f.get("kinds") or {}).items():
                    kinds[a] = kinds.get(a, 0) + int(b or 0)
            reasons = [r for f in recs for r in f.get("reasons") or []]
            return "%s: %d of %d timed executions failed (%s)%s" % (
                name, sum(int(f.get("failed") or 0) for f in recs), sum(int(f.get("total") or 0) for f in recs),
                ", ".join("%s %d" % kv for kv in sorted(kinds.items())), ("; " + "; ".join(reasons)) if reasons else "")
        xs = self.execs(s, q)
        if not xs:
            raise ValueError("no executions of %s on %s" % (q, s))
        if kind == "mk":
            p = {k: self.pctl(xs, k) for k in (10, 50, 90, 95, 99)}
            return "%s: p10 %s ms, p50 %s ms, p90 %s ms, p95 %s ms, p99 %s ms, max %s ms, n %d" % (
                name, t_ms(p[10]), t_ms(p[50]), t_ms(p[90]), t_ms(p[95]), t_ms(p[99]), t_ms(max(xs)), len(xs))
        if kind == "dp":
            k = int(parts[3])
            return "%s, execution %d of %d: %s ms" % (name, k + 1, len(xs), t_ms(xs[k]))
        raise KeyError(parts)

    def load_error_keys(self, pfx):
        """The count key of every error group and failed request of every load attempt both documents hold."""
        out = []
        for s, (j, k) in self.where.items():
            if j > self.n:
                continue
            ing = self.pt(j, "TC-ING-01").get(k) or {}
            loads = [("%s|le|%s|%s" % (pfx, s, r), v) for r, v in (ing.get("load_errors") or {}).items()]
            loads += [("%s|lee|%s|%s|%s" % (pfx, s, r, x.get("attempt")), x)
                      for r, lst in (ing.get("load_errors_earlier") or {}).items() for x in lst]
            for kk, v in loads:
                for t, tv in (v.get("targets") or {}).items():
                    out += ["%s|%s|g%d|count" % (kk, t, i) for i in range(len(tv.get("groups") or []))]
                    out += ["%s|%s|r%d|cnt" % (kk, t, i) for i in range(len(tv.get("requests") or []))]
        return out

    def _tot(self, kind, s):
        j, k = self.where[s]
        if kind == "sto":
            return self.pt(j, "TC-STO-01")["summary"]["1"]["bytes"][k + "_disk"]["total"]
        return self.pt(j, "TC-ING-01")[k]["rounds"]["1"]["rows_per_s"]

    def _first(self, s):
        j, k = self.where[s]
        return {q: ((v.get(k) or {}).get("rounds") or {}).get("1") for q, v in self.pt(j, "TC-SER-02").items()
                if ((v.get(k) or {}).get("rounds") or {}).get("1") is not None}

    def _settings(self, j):
        o = ((self.d[j].get("systems") or {}).get("os_cluster_settings") or {}).get(self.rid[j]) or {}
        return o.get("settings") or ((o.get("timed") or {}).get("start")) or {}


def _close(a, b):
    if isinstance(a, str) or isinstance(b, str) or a is None or b is None:
        return str(a) == str(b)
    return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))


TIP = re.compile(r'data-t="([^"]*)"><title>([^<]*)</title>')


def check(pages: dict, f1: str, f2: str, *more: str) -> dict:
    """Compare every number span and every tooltip of the pages ({name: html}) with the figures recomputed from the
    files (job 1, job 2, then each later job's) and the files beside them (the answer evidence)."""
    fs = [f1, f2] + list(more)
    T = Truth(_jl(f1), _jl(f2), {j: os.path.dirname(os.path.abspath(f)) for j, f in enumerate(fs, 1)},
              [_jl(f) for f in more])
    n, diffs, unknown = 0, [], []
    for name, page in pages.items():
        for k, v, text in SPAN.findall(page):
            parts = html.unescape(k).split("|")
            v = html.unescape(v)
            try:
                want, wtext = T.value(parts[1:])
            except (KeyError, IndexError, TypeError, ValueError) as ex:
                unknown.append((name, k, repr(ex)))
                continue
            n += 1
            shown = html.unescape(re.sub(r"<[^>]+>", "", text)).replace("\u00a0", " ").strip()
            got = v if isinstance(want, str) else float(v)
            if not _close(got, want):
                diffs.append({"page": name, "key": k, "page_value": v, "recomputed": want})
            elif isinstance(want, str):
                lab = "no diff." if want == "nd" else T.nm[want]
                if lab not in shown:
                    diffs.append({"page": name, "key": k, "page_text": shown, "recomputed_text": lab})
            elif shown != wtext:
                diffs.append({"page": name, "key": k, "page_text": shown, "recomputed_text": wtext})
    for name, page in pages.items():                   # D-433: every tooltip
        for k, text in TIP.findall(page):
            parts = html.unescape(k).split("|")
            try:
                want = T.tip(parts[1:])
            except (KeyError, IndexError, TypeError, ValueError) as ex:
                unknown.append((name, k, repr(ex)))
                continue
            n += 1
            if html.unescape(text) != want:
                diffs.append({"page": name, "key": k, "page_text": html.unescape(text), "recomputed_text": want})
    diffs += [{"page": p, "key": k, "unknown": why} for p, k, why in unknown]
    # D-459: where a pair's P95 ratio favours the system its medians do not, the matrix cell and the overall line
    # that show it name both systems. D-460: where the medians call no side and the whole P95 interval is on one
    # side of 1, they name the P95-lower system (the cell also its P95 ratio). Neither names a side otherwise.
    for name, page in pages.items():
        shown = {html.unescape(k) for k, _, _ in SPAN.findall(page)}
        for k in shown:
            parts = k.split("|")
            mx = len(parts) == 5 and parts[1] == "mx" and parts[4] == "geo"
            if mx:
                pk = "%s_%s" % (parts[2], parts[3]) if "%s_%s" % (parts[2], parts[3]) in T.ov else \
                    "%s_%s" % (parts[3], parts[2])
            elif len(parts) == 4 and parts[1] == "po" and parts[3] == "geo" and parts[2] in T.pairs:
                pk = parts[2]
            else:
                continue
            s50, s95, called, called95 = T.sides(pk)
            if s50 is None:
                continue
            if called and s50 != s95:
                need, why = ("side50", "side95"), "P95 and medians disagree and the page does not say so"
            elif not called and called95:
                need, why = ("side95", "x") if mx else ("side95",), ("no side on medians, the P95 interval is off "
                                                                      "1 and the page does not say so")
            else:
                need, why = (), ""
            for w in need:
                kw = "|".join(parts[:-1] + [w])
                if kw not in shown:
                    diffs.append({"page": name, "key": kw, "missing": why})
            for w in {"side50", "side95"} - set(need):
                kw = "|".join(parts[:-1] + [w])
                if kw in shown:
                    diffs.append({"page": name, "key": kw, "extra": "names a side no rule calls for"})
    # D-436: every system with failed timed executions of a query shows them in its lane and in the detail view
    for name, page in pages.items():
        pfx = "f" if name == "full" else "c"
        tk = {html.unescape(k) for k, _ in TIP.findall(page)}
        for s, (j, k) in T.where.items():
            if j > T.n:
                continue
            for q, recs in (T.run[j].get("serial_failures") or {}).items():
                if any(f.get("system") == k and f.get("test") == "TC-SER-01" for f in recs):
                    for kind in (("fz",) if s in T.ctl else ("fl", "fz")):
                        if "%s|%s|%s|%s" % (pfx, kind, q, s) not in tk:
                            diffs.append({"page": name, "key": "%s|%s|%s|%s" % (pfx, kind, q, s),
                                          "missing": "failed executions not drawn"})
    # every load error of every attempt of both jobs must be on both pages (D-176, D-427)
    for name, page in pages.items():
        pfx = "f" if name == "full" else "c"
        keys = {html.unescape(k) for k, _, _ in SPAN.findall(page)}
        for want in T.load_error_keys(pfx):
            if want not in keys:
                diffs.append({"page": name, "key": want, "missing": "a load error of the documents is not shown"})
    return {"values": n, "differences": len(diffs), "diffs": diffs}
