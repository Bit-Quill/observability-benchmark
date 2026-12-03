# SPDX-License-Identifier: Apache-2.0
"""D-418: the independent check of the three-system combined page (obench.report.combined.three).

A second implementation that shares no code with the generator. From the raw unit records of both jobs of each
stack (job 1: OS-OPT + ClickHouse, job 2: OS-GEN + ClickHouse) it recomputes every number on the page (the manifest:
data-k, data-v, text): the value must equal its recomputation (relative 1e-9) and the text must be the recomputed
value formatted by the page's rules, written again here. From the merged reports it takes only the scoring decisions
(scored queries, exclusions, catalog `unscored`), job 1's OS-OPT/ClickHouse verdicts and intervals, the recorded
versions, service software, engine modes and cluster settings. The OS-GEN pairs' intervals are recomputed with a
bootstrap written again here (one round: B draws of the median, numerator first, seed crc32('<pair>:<run>:<q>')).
A key it does not know is a difference. D-444: the P95 figures (per query and system, per pair and query with
intervals, per pair, the typical query) are recomputed with a type-7 P95 and a P95 bootstrap written again here
(the same draws, seeds crc32('p95two:<job 1 run>:<q>') for OS-OPT/ClickHouse and crc32('p95:<pair>:<job 2 run>:<q>')
for the OS-GEN pairs).

    check(numbers, raw_root, blocks, files=None) -> {checked, diffs: [...], keys}

blocks: [{wl, label, label_gen, stack, run, run_gen, report, report_gen, campaign}].
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import zlib
from decimal import Decimal, ROUND_HALF_UP

import numpy as np

B = 10000
TIE = 0.05
PAIRS = (("opt", "ch"), ("gen", "ch"), ("gen", "opt"))
VERDICT = {"lower latency: ch": "ch", "lower latency: os": "opt", "no measurable difference": "nd"}
VMARK = {"ch": "CH", "opt": "OPT", "gen": "GEN", "nd": "="}
OUT = {"failed": "failed executions", "no_timing": "no timed result", "answers": "answers differed (TC-VAL-01)",
       "other": "left out by the run's scoring"}
MINUS = "\u2212"


# ------------------------------------------------------------------ formats, written again
def _rhu(v, nd):
    return Decimal(v).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP)


def f_ms(v):
    a = abs(v)
    return ("%s" % _rhu(a, 1) if a < 100 else "{:,}".format(int(_rhu(a, 0)))) + " ms"


def f_pct(r):
    p = (r - 1) * 100
    a = abs(p)
    s = str(_rhu(a, 1)) if a < 10 else "{:,}".format(int(_rhu(a, 0)))
    return ("" if s == "0.0" else ("+" if p > 0 else MINUS if p < 0 else "")) + s + "%"


def f_lim(x):
    return "\u00b1" + f_pct(1 + x).lstrip("+")


def f_chg(x):
    return f_pct(1 + x).lstrip("+")


FMT = {"ms": f_ms, "pct": f_pct, "lim": f_lim, "chg": f_chg, "int": str,
       "gb": lambda b: "%s GB" % _rhu(b / 1e9, 2), "x2": lambda r: "%s\u00d7" % _rhu(r, 2),
       "rate": lambda v: "{:,}".format(int(_rhu(v, 0))), "rows": lambda n: "{:,}".format(n),
       "failed": lambda n: "%d failed" % n, "left": lambda n: "%d left out" % n, "nx": lambda n: "n=%d" % n}


# ------------------------------------------------------------------ raw records
def _load(p):
    with open(p, "rb") as f:
        return json.loads(f.read())


def _att(rdir, unit):
    p = os.path.join(rdir, unit, "manifest.json")
    if not os.path.isfile(p):
        return None
    return os.path.join(rdir, unit, "a%d" % _load(p)["current"])


def _rows(d):
    import pyarrow.parquet as pq
    with open(os.path.join(d, "requests.parquet"), "rb") as f:
        t = pq.read_table(io.BytesIO(f.read())).to_pylist()
    return sorted(t, key=lambda r: r["t_start_ns"] or 0)


def _engine(status, http):
    return status in ("timeout", "rejected") or (status == "error" and (http or 0) >= 500)


def _median(xs):
    return float(np.median(np.asarray(xs, float)))


def _geo(xs):
    xs = list(xs)
    return math.exp(sum(math.log(x) for x in xs) / len(xs)) if xs else None


class Side:
    """One system of one run, from its counted attempts."""

    def __init__(self, rdir, sfx):
        self.hot, self.fails, self.first, self.nc_fails, self.seen = {}, {}, {}, {}, set()
        for r in _rows(_att(rdir, "r1-TC-SER-01-" + sfx)):
            self.seen.add(r["qid"])
            if r["purpose"] != "hot":
                continue
            if r["status"] == "ok":
                self.hot.setdefault(r["qid"], []).append(r["latency_ms"])
            else:
                self.hot.setdefault(r["qid"], [])
                self.fails.setdefault(r["qid"], []).append(r)
        for r in _rows(_att(rdir, "r1-TC-SER-02-" + sfx)):
            if r["purpose"] == "first_run":
                self.first[r["qid"]] = r
        d = _att(rdir, "r1-TC-SER-04-cs") if sfx == "cs" else None
        if d:
            for r in _rows(d):
                if r["purpose"] == "hot" and r["status"] != "ok":
                    self.nc_fails.setdefault(r["qid"], []).append(r)
        d = _att(rdir, "r1-TC-AA-01-" + sfx)
        self.aa = _load(os.path.join(d, "result.json")).get("drift_p90") if d else None
        d = _att(rdir, "r1-TC-ING-01-" + sfx)
        self.ing = _load(os.path.join(d, "result.json")) if d and os.path.exists(os.path.join(d, "result.json")) \
            else None
        d = _att(rdir, "r1-TC-STO-01-" + sfx)
        self.sto = _load(os.path.join(d, "result.json")) if d and os.path.exists(os.path.join(d, "result.json")) \
            else None

    def failed(self, q):
        """[(test, ms)] of the engine-side failed scored executions, in the order the page lists them."""
        out = [("TC-SER-01", round(r["latency_ms"] or 0, 1)) for r in self.fails.get(q, [])
               if _engine(r["status"], r["http_status"])]
        f = self.first.get(q)
        if f and f["status"] != "ok" and _engine(f["status"], f["http_status"]):
            out.append(("TC-SER-02", f["latency_ms"]))
        out += [("TC-SER-04", round(r["latency_ms"] or 0, 1)) for r in self.nc_fails.get(q, [])
                if _engine(r["status"], r["http_status"])]
        return out

    def disk(self, t=None):
        tg = (self.sto or {}).get("targets") or {}

        def v(x):
            if x.get("segments") and not x.get("bytes_on_disk"):  # D-467: OpenSearch live segments, written again
                return sum(d["bytes"] for d in x["segments"].values())
            return x.get("bytes_on_disk") or x.get("bytes") or 0
        return v(tg[t]) if t else sum(v(x) for x in tg.values())


def _p95(xs):
    """D-444: type-7 P95 on the recorded decimals, written again here."""
    a = sorted(Decimal(repr(float(x))) for x in xs)
    h = Decimal(len(a) - 1) * Decimal("0.95")
    lo = int(h)
    v = a[lo] + ((a[lo + 1] - a[lo]) * (h - lo) if lo + 1 < len(a) else 0)
    return float(v)


def _bq95(rng, xs):
    """D-444: B replicates of the P95 of one round, from the same draws as _bmed."""
    a = np.asarray(xs, float)
    n = a.size
    rng.integers(0, 1, size=(B, 1))
    idx = np.floor(rng.random((B, n)) * n).astype(int)
    return np.percentile(a[idx], 95, axis=1)


def _bmed(rng, xs):
    a = np.asarray(xs, float)
    n = a.size
    rng.integers(0, 1, size=(B, 1))               # the round draw of a one-round sample
    idx = np.floor(rng.random((B, n)) * n).astype(int)
    return np.median(a[idx], axis=1)


def _osk(j):
    return {1: "opt", 2: "gen"}.get(j, "os%d" % j)


def _chk(j):
    return "ch" if j == 1 else "ch%d" % j


class Stack:
    def __init__(self, raw_root, b):
        self.b = b
        # D-454: job 1, job 2, then every later job of the stack (b["later"] lists job 2 onwards)
        later = b.get("later") or [{"label": b.get("label_gen"), "run": b["run_gen"], "report": b["report_gen"]}]
        self.n = 1 + len(later)
        runs = [b["run"]] + [x["run"] for x in later]
        dd = {j: os.path.join(raw_root, b["stack"], "conductor", r) for j, r in enumerate(runs, 1)}
        self.S = {}
        for j in dd:
            self.S[_osk(j)] = Side(dd[j], "os")
            self.S[_chk(j)] = Side(dd[j], "cs")
        self.R = {1: _load(b["report"])}
        for j, x in enumerate(later, 2):
            self.R[j] = _load(x["report"])
        self.R1, self.R2 = self.R[1], self.R[2]
        self.runs = dict(enumerate(runs, 1))
        self.oss = [_osk(j) for j in dd]
        self.comp = ["ch"] + self.oss
        self.ctl = [_chk(j) for j in dd if j > 1]
        pp = [(s, "ch") for s in self.oss]
        pp += sorted(((self.oss[k], self.oss[i]) for i in range(self.n) for k in range(i + 1, self.n)),
                     key=lambda x: (self.oss.index(x[1]), self.oss.index(x[0])))
        self.pairs = tuple(pp)
        self.env = {}
        self.val = {}
        for s, d in ((_osk(j), dd[j]) for j in dd):
            p = os.path.join(d, "env.redacted.json")
            self.env[s] = (_load(p).get("os") or {}) if os.path.exists(p) else {}
            self.val[s] = {t: _load(os.path.join(_att(d, "r1-%s-both" % t), "result.json")).get("counts") or {}
                           for t in ("TC-VAL-01", "TC-VAL-02")}
        un = set()
        for R in self.R.values():
            un |= set((R.get("catalog") or {}).get("unscored") or {})
        timed = set()
        for x in self.S.values():
            timed |= x.seen
        self.cand = sorted(q for q in timed if q not in un)
        self.out = {}
        for s, R in [(s, (self.R[int(s[2:]) if s.startswith("os") else {"opt": 1, "gen": 2}[s]] if not
                           s.startswith("ch") else None)) for s in self.S]:
            r0 = R["runs"][0] if R else {}
            ex = r0.get("excluded") or {}
            o = {}
            for q in self.cand:
                if self.S[s].failed(q):
                    o[q] = "failed"
                elif not self.S[s].hot.get(q):
                    o[q] = "no_timing"
                elif R is not None and q in (ex.get("answers") or []):
                    o[q] = "answers"
                elif R is not None and q not in (r0.get("scored_ids") or []) and q not in (ex.get("failed") or []):
                    o[q] = "other"
            self.out[s] = o
        self.sc = {s: [q for q in self.cand if q not in self.out[s]] for s in self.comp}
        self.aa = {s: self.S[s].aa for s in self.comp}
        blk = ((self.R1.get("summary") or {}).get("runs") or {}).get(b["run"], {}).get("queries") or {}
        self.rep = blk
        self.cmp = {}
        for a, c in self.pairs:
            k = "%s_%s" % (a, c)
            self.cmp[k] = {}
            for q in self.cand:
                if q not in self.sc[a] or q not in self.sc[c]:
                    continue
                num, den = self.S[a].hot[q], self.S[c].hot[q]
                ratio = _median(num) / _median(den)
                if k == "opt_ch":
                    x = blk[q]
                    lo, hi, v = x["lo"], x["hi"], VERDICT[x["reading"]]
                else:
                    rng = np.random.default_rng(zlib.crc32(("%s:%s:%s" % (k, b["run_gen"], q)).encode()))
                    rr = _bmed(rng, num) / _bmed(rng, den)
                    lo, hi = float(np.percentile(rr, 2.5)), float(np.percentile(rr, 97.5))
                    t = self.thr(a, c)
                    v = (a if ratio < 1 else c) if ((lo > 1 or hi < 1) and abs(ratio - 1) > t) else "nd"
                self.cmp[k][q] = {"r": ratio, "lo": lo, "hi": hi, "v": v}
        self.three = [q for q in self.cand if all(q in self.sc[s] for s in self.comp)]
        # D-444: the P95 figures, seeds as the two-system report (OS-OPT/ClickHouse) and the three-system report
        self.c95, self.p95g = {}, {}
        for a, c in self.pairs:
            k = "%s_%s" % (a, c)
            self.c95[k], lg = {}, []
            for q in self.cmp[k]:
                num, den = self.S[a].hot[q], self.S[c].hot[q]
                seed = ("p95two:%s:%s" % (b["run"], q)) if k == "opt_ch" else ("p95:%s:%s:%s" % (k, b["run_gen"], q))
                rng = np.random.default_rng(zlib.crc32(seed.encode()))
                rr = _bq95(rng, num) / _bq95(rng, den)
                self.c95[k][q] = {"r": _p95(num) / _p95(den), "lo": float(np.percentile(rr, 2.5)),
                                  "hi": float(np.percentile(rr, 97.5))}
                lg.append(np.log(rr))
            if lg:
                g = np.exp(np.mean(np.vstack(lg), axis=0))
                self.p95g[k] = {"geo": _geo(x["r"] for x in self.c95[k].values()),
                                "lo": float(np.percentile(g, 2.5)), "hi": float(np.percentile(g, 97.5))}
        self.spreads = {c: {q: _median(self.S[c].hot[q]) / _median(self.S["ch"].hot[q]) for q in self.sc["ch"]
                            if self.S[c].hot.get(q) and q not in self.out[c]} for c in self.ctl}
        self.spread = self.spreads["ch2"]

    def thr(self, a, c):
        return max([TIE] + [x for x in (self.aa[a], self.aa[c]) if x is not None])

    def med(self, s, q):
        return _median(self.S[s].hot[q])

    def job(self, s):
        return {"opt": 1, "gen": 2}.get(s) or int(s[2:])

    def dom(self, s, f):
        R, run = self.R[self.job(s)], self.runs[self.job(s)]
        if f == "mode":
            hw = ((R.get("systems") or {}).get("hardware") or {}).get(run) or {}
            return str(self.env[s].get("engine_mode") or ((hw.get("os") or {}).get("domain_config") or {})
                       .get("engine_mode") or "not recorded")
        if f == "version":
            return str((((R.get("systems") or {}).get("versions") or {}).get(run) or {}).get("os_version_number"))
        if f == "nodes":            # D-463: the domain's shape as its own run recorded it
            dc = ((((R.get("systems") or {}).get("hardware") or {}).get(run) or {}).get("os") or {}).get(
                "domain_config") or {}
            dn, ms, eb = dc.get("data_nodes") or {}, dc.get("masters") or {}, dc.get("ebs") or {}
            if not dn.get("instance_type"):
                return "not recorded"
            t = "%s \u00d7 %s data nodes" % (dn.get("count"), dn["instance_type"])
            if ms.get("count"):
                t += ", %s \u00d7 %s dedicated masters" % (ms["count"], ms.get("instance_type"))
            if eb.get("gb"):
                t += ", %s GB %s per data node" % (eb["gb"], eb.get("type") or "")
            return t.rstrip()
        return str(R["runs"][0].get("service_software"))

    def settings(self, s):
        R = self.R[self.job(s)]
        c = list(((R.get("systems") or {}).get("os_cluster_settings") or {}).values())
        st = ((c[0].get("timed") or {}).get("start") or {}) if len(c) == 1 else {}
        return {k: "%s (%s)" % (v.get("value"), v.get("source")) for k, v in st.items()}


def value(p, X):
    """(value, format) of one block key (the parts after <wl>|<label>)."""
    S = X.S
    if p == ["n3"]:
        return len(X.three), "int"
    if p[0] == "gm":
        return _geo(X.med(p[1], q) for q in X.three), "ms"
    if p[0] == "gm95":
        return _geo(_p95(S[p[1]].hot[q]) for q in X.three), "ms"
    if p[0] == "pair" and p[2] == "p95":
        return X.p95g[p[1]][p[3]], "pct"
    if p[0] == "pair":
        k = p[1]
        a, c = k.split("_")
        qs = X.cmp[k]
        if p[2] == "geo":
            return _geo(x["r"] for x in qs.values()), "pct"
        if p[2] == "n":
            return len(qs), "int"
        if p[2] == "thr":
            return X.thr(a, c), "lim"
        if p[2] == "count":
            return sum(1 for x in qs.values() if x["v"] == p[3]), "int"
    if p[0] == "aa":
        return X.aa[p[1]], "lim"
    if p[0] == "spread":
        sp = X.spread
        if p[1] in X.ctl:                              # D-454: a later job's control
            sp, p = X.spreads[p[1]], p[1:]
        lrs = sorted(abs(math.log(r)) for r in sp.values())
        worst = max(sorted(sp), key=lambda q: abs(math.log(sp[q])))
        return {"n": (len(sp), "int"), "geo": (_geo(sp.values()), "pct"),
                "med_change": (math.exp(float(np.median(lrs))) - 1, "chg"),
                "p90_change": (math.exp(lrs[min(len(lrs) - 1, int(math.ceil(0.9 * len(lrs))) - 1)]) - 1, "chg"),
                "max": (sp[worst], "pct"), "worst": (worst, "str")}[p[1]]
    if p[0] == "sto":
        return S[p[1]].disk(p[2] if len(p) > 2 else None), "gb"
    if p[0] == "sto_ratio":
        return S[p[1]].disk() / S["ch"].disk(), "x2"
    if p[0] == "parquet":
        return sum(v["manifest_bytes"] or 0 for v in (S["opt"].sto.get("dataset") or {}).values()), "gb"
    if p[0] == "ing":
        return S[p[1]].ing["rows_per_s"], "rate"
    if p[0] == "ing_rows":
        return S[p[1]].ing["rows"], "rows"
    if p[0] == "val":
        return X.val[p[1]][p[2]][p[3]], "int"
    if p[0] == "dom":
        return X.dom(p[1], p[2]), "str"
    if p[0] == "set":
        return X.settings(p[1]).get("|".join(p[2:]), "not recorded"), "str"
    if p == ["set_diff"]:
        SS = [X.settings(s) for s in X.oss]
        return sum(1 for k in set().union(*SS) if any(d.get(k) != SS[0].get(k) for d in SS[1:])), "int"
    if p[0] == "left":
        return len(X.out[p[1]]), "left"
    q = p[0]
    if p[1] == "med":
        return X.med(p[2], q), "ms"
    if p[1] == "p95":
        return _p95(S[p[2]].hot[q]), "ms"
    if p[1] == "nx":
        return len(S[p[2]].hot[q]), "nx"
    if p[1] in ("r95", "lo95", "hi95"):
        return X.c95[p[2]][q][{"r95": "r", "lo95": "lo", "hi95": "hi"}[p[1]]], "pct"
    if p[1] in ("r", "lo", "hi", "v"):
        x = X.cmp[p[2]][q]
        return (x["v"], "verdict") if p[1] == "v" else (x[p[1]], "pct")
    if p[1] == "out":
        return X.out[p[2]][q], "out"
    if p[1] == "failed":
        return len(S[p[2]].failed(q)), "failed"
    if p[1] == "fail_ms":
        fl = sorted(S[p[2]].failed(q), key=lambda t: ("TC-SER-01", "TC-SER-02", "TC-SER-04").index(t[0]))
        return fl[int(p[3])][1], "ms"
    if p[1] == "spread" and len(p) == 2:
        return X.spread[q], "pct"
    if p[1] == "spread" and len(p) == 3 and p[2] in X.ctl:
        return X.spreads[p[2]][q], "pct"
    raise KeyError("|".join(p))


def marks(X, multi):
    """D-466, recomputed: the verdict mark each system's cells show. A page of two jobs: CH, OPT, GEN. A page of more:
    from each OpenSearch system's name as its job's merged report records it (systems.os_system, the first stack's
    that has one): "OS-GEN (r8g.4xlarge)" is GEN.r8g; without such a name the two-job mark or the key in capitals; a
    mark two systems would share is replaced by each one's key in capitals."""
    if not multi:
        return dict(VMARK)
    names, keys = {}, []
    for st in X.values():
        for j in sorted(st.R):
            s = _osk(j)
            if s not in keys:
                keys.append(s)
            nm = ((st.R[j].get("systems") or {}).get("os_system") or {}).get(st.runs[j])
            if nm and s not in names:
                names[s] = nm
    out = {"nd": "=", "ch": "CH"}
    for s in keys:
        m = re.match(r"OS-(GEN|OPT) ?\(([a-z0-9]+)\.", names.get(s) or "")
        out[s] = (m.group(1) + "." + m.group(2)) if m else VMARK.get(s, s.upper())
    cnt = {}
    for s in keys:
        cnt[out[s]] = cnt.get(out[s], 0) + 1
    for s in [s for s in keys if cnt[out[s]] > 1]:
        out[s] = s.upper()
    return out


def check(numbers, raw_root, blocks, files=None):
    from .combinedcheck import _files
    X = {(b["wl"], b["label"]): Stack(raw_root, b) for b in blocks}
    MK = marks(X, any(st.n > 2 for st in X.values()))
    diffs, n = [], 0
    F = None
    if files is not None:
        F = _files(raw_root, files)
        diffs += F[2]
        n += len(files) - len(F[2])
    for x in numbers:
        k, v, t = x["k"], x["v"], x["text"]
        p = k.split("|")
        try:
            if p[0] == "files":
                if F is None:
                    raise KeyError(k)
                counted, earlier, _ = F
                w, kind = {"counted": (len(counted), "count"), "earlier": (len(earlier), "count"),
                           "counted_bytes": (sum(files[f]["bytes"] for f in counted), "count")}[p[1]]
            else:
                w, kind = value(p[2:], X[(p[0], p[1])])
        except KeyError:
            diffs.append({"key": k, "why": "not recomputed"})
            continue
        except Exception as ex:  # noqa: BLE001  a value that cannot be recomputed is a difference
            diffs.append({"key": k, "why": "%s: %s" % (type(ex).__name__, ex)})
            continue
        n += 1
        if kind in ("str", "verdict", "out"):
            want = {"verdict": MK, "out": OUT}.get(kind, {}).get(w, w.upper() if kind == "verdict" else w)
            if v != w or t != want:
                diffs.append({"key": k, "page": v, "text": t, "recomputed": w, "expected": want})
            else:
                n += 1
            continue
        if w is None or not (w == v or abs(w - v) <= 1e-9 * max(1.0, abs(w), abs(v))):
            diffs.append({"key": k, "page": v, "recomputed": w})
            continue
        n += 1
        want = "{:,}".format(w) if kind == "count" else FMT[kind](w)
        if t != want:
            diffs.append({"key": k, "text": t, "expected": want})
    return {"checked": n, "diffs": diffs, "keys": len({x["k"] for x in numbers})}
